# tools/health.py
from garmin_client import get_client
from datetime import datetime, timedelta, timezone
from tools.local_time import local_today
from concurrent.futures import ThreadPoolExecutor

def resolve_date(date_str: str) -> str:
    """Resolve 'today' and 'yesterday' to ISO date strings.

    Note: Garmin files sleep under the wake-up date, so 'last night's sleep'
    should pass today's date, not yesterday's.
    """
    if date_str == 'today':
        return local_today().isoformat()
    if date_str == 'yesterday':
        return (local_today() - timedelta(days=1)).isoformat()
    return date_str

def _epoch_ms_iso(ms, suffix: str = "") -> str | None:
    """Epoch-ms -> ISO string (seconds precision), None if missing/invalid.

    Garmin's *Local fields encode local wall-clock as if it were UTC, so the
    result is the wall-clock time (suffix ""); the GMT fields get "Z".
    """
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return dt.replace(tzinfo=None).isoformat(timespec="seconds") + suffix


def get_sleep(date: str) -> dict:
    """
    Get sleep quality and recovery metrics for a given date.

    Args:
        date: Date string in YYYY-MM-DD format
    """
    date = resolve_date(date)

    client = get_client()
    sleep_raw = client.get_sleep_data(date)

    dto = sleep_raw['dailySleepDTO']
    scores = dto.get('sleepScores', {})
    sleep_need = dto.get('sleepNeed', {})

    total_secs = dto.get('sleepTimeSeconds') or 0

    deep_secs  = dto.get('deepSleepSeconds') or 0
    light_secs = dto.get('lightSleepSeconds') or 0
    rem_secs   = dto.get('remSleepSeconds') or 0
    awake_secs = dto.get('awakeSleepSeconds') or 0

    # Percentages are of total time in bed (asleep + awake), so the Awake
    # segment reflects the same time base as the sleep stages and the
    # displayed hours add up to 100%.
    time_in_bed_secs = total_secs + awake_secs

    def pct(secs):
        return round(secs / time_in_bed_secs * 100, 1) if time_in_bed_secs else None

    return {
        'date':                 dto.get('calendarDate'),
        'sleep_score':          scores.get('overall', {}).get('value'),
        'sleep_score_label':    scores.get('overall', {}).get('qualifierKey'),
        'total_sleep_hrs':      round(total_secs / 3600, 2),
        'deep_sleep_hrs':       round(deep_secs / 3600, 2),
        'light_sleep_hrs':      round(light_secs / 3600, 2),
        'rem_sleep_hrs':        round(rem_secs / 3600, 2),
        'awake_hrs':            round(awake_secs / 3600, 2),
        'deep_pct':             pct(deep_secs),
        'light_pct':            pct(light_secs),
        'rem_pct':              pct(rem_secs),
        'awake_pct':            pct(awake_secs),
        'awake_count':          dto.get('awakeCount'),
        'sleep_start_local':    _epoch_ms_iso(dto.get('sleepStartTimestampLocal')),
        'sleep_end_local':      _epoch_ms_iso(dto.get('sleepEndTimestampLocal')),
        'sleep_start_gmt':      _epoch_ms_iso(dto.get('sleepStartTimestampGMT'), 'Z'),
        'sleep_end_gmt':        _epoch_ms_iso(dto.get('sleepEndTimestampGMT'), 'Z'),
        'avg_hr':               dto.get('avgHeartRate'),
        'resting_hr':           sleep_raw.get('restingHeartRate'),
        'avg_hrv':              sleep_raw.get('avgOvernightHrv'),
        'hrv_status':           sleep_raw.get('hrvStatus'),
        'avg_respiration':      dto.get('averageRespirationValue'),
        'avg_stress':           dto.get('avgSleepStress'),
        'body_battery_change':  sleep_raw.get('bodyBatteryChange'),
        'sleep_need_hrs':       round((sleep_need.get('actual') or 0) / 60, 1),
        'sleep_need_feedback':  sleep_need.get('feedback'),
        'feedback':             dto.get('sleepScoreFeedback'),
    }


def get_daily_readiness(date: str) -> dict:
    """
    Get recovery-focused daily readiness metrics for a given date — HRV,
    body battery (with start/current/highest/lowest levels), and daily
    activity & stress stats (RHR, stress, steps).

    Args:
        date: Date string in YYYY-MM-DD format, or 'today' / 'yesterday'
    """
    date = resolve_date(date)

    client = get_client()

    hrv_raw          = client.get_hrv_data(date)
    body_battery_raw = client.get_body_battery(date)
    summary_raw      = client.get_user_summary(date) or {}

    # HRV
    hrv = (hrv_raw or {}).get('hrvSummary', {})
    hrv_clean = {
        'last_night_avg':  hrv.get('lastNightAvg'),
        'weekly_avg':      hrv.get('weeklyAvg'),
        'status':          hrv.get('status'),
        'baseline_low':    hrv.get('baseline', {}).get('balancedLow'),
        'baseline_high':   hrv.get('baseline', {}).get('balancedUpper'),
        'feedback':        hrv.get('feedbackPhrase'),
    }

    # Body battery
    bb = body_battery_raw[0] if body_battery_raw else {}
    bb_events = [
        {
            'type':     e.get('eventType'),
            'impact':   e.get('bodyBatteryImpact'),
            'feedback': e.get('shortFeedback'),
        }
        for e in bb.get('bodyBatteryActivityEvent', [])
    ]

    bb_clean = {
        'charged':       bb.get('charged'),
        'drained':       bb.get('drained'),
        'start_level':   summary_raw.get('bodyBatteryAtWakeTime'),
        'current_level': summary_raw.get('bodyBatteryMostRecentValue'),
        'highest':       summary_raw.get('bodyBatteryHighestValue'),
        'lowest':        summary_raw.get('bodyBatteryLowestValue'),
        'during_sleep':  summary_raw.get('bodyBatteryDuringSleep'),
        'feedback':      (summary_raw.get('bodyBatteryDynamicFeedbackEvent') or {}).get('feedbackShortType'),
        'events':        bb_events,
    }

    # Daily activity & stress stats from user summary
    daily_stats = {
        'resting_hr':          summary_raw.get('restingHeartRate'),
        'resting_hr_7day_avg': summary_raw.get('lastSevenDaysAvgRestingHeartRate'),
        'avg_stress':          summary_raw.get('averageStressLevel'),
        'max_stress':          summary_raw.get('maxStressLevel'),
        'total_steps':         summary_raw.get('totalSteps'),
        'active_seconds':      summary_raw.get('activeSeconds'),
    }

    return {
        'date':         date,
        'hrv':          hrv_clean,
        'body_battery': bb_clean,
        'daily_stats':  daily_stats,
    }


def get_training_status(date: str) -> dict:
    """
    Get training status for a given date — acute:chronic workload ratio,
    training load balance, training status phrase, sport, and VO2max
    (running and cycling).

    Args:
        date: Date string in YYYY-MM-DD format, or 'today' / 'yesterday'
    """
    date = resolve_date(date)

    client = get_client()
    training_raw = client.get_training_status(date) or {}

    # Training status (per-device map — take the first device)
    ts = training_raw.get('mostRecentTrainingStatus', {}) \
                     .get('latestTrainingStatusData', {}) or {}
    device_id = next(iter(ts), None) if ts else None
    ts_data = ts.get(device_id, {}) if device_id else {}
    acwr = ts_data.get('acuteTrainingLoadDTO', {}) or {}

    load_balance = training_raw.get('mostRecentTrainingLoadBalance', {}) \
                               .get('metricsTrainingLoadBalanceDTOMap', {}) or {}
    lb_data = load_balance.get(device_id, {}) if device_id else {}

    # VO2max
    vo2 = training_raw.get('mostRecentVO2Max', {}) or {}
    vo2_clean = {
        'running': (vo2.get('generic') or {}).get('vo2MaxPreciseValue'),
        'cycling': (vo2.get('cycling') or {}).get('vo2MaxPreciseValue'),
    }

    return {
        'date':         date,
        'status':       ts_data.get('trainingStatusFeedbackPhrase'),
        'sport':        ts_data.get('sport'),
        'acwr':         acwr.get('dailyAcuteChronicWorkloadRatio'),
        'acwr_status':  acwr.get('acwrStatus'),
        'load_balance': lb_data.get('trainingBalanceFeedbackPhrase'),
        'vo2max':       vo2_clean,
        # Detail for the Training Status page (/training-status) — read from
        # the same payload, so no extra Garmin call.
        'acute_load':          acwr.get('dailyTrainingLoadAcute'),
        'chronic_load':        acwr.get('dailyTrainingLoadChronic'),
        'chronic_load_min':    acwr.get('minTrainingLoadChronic'),
        'chronic_load_max':    acwr.get('maxTrainingLoadChronic'),
        'load_focus': {
            'anaerobic':     _load_focus_bar(lb_data, 'Anaerobic'),
            'aerobic_high':  _load_focus_bar(lb_data, 'AerobicHigh'),
            'aerobic_low':   _load_focus_bar(lb_data, 'AerobicLow'),
        },
    }


def _load_focus_bar(lb: dict, name: str) -> dict:
    """One load-focus category: the 4-week load and Garmin's target range."""
    return {
        'load': lb.get(f'monthlyLoad{name}'),
        'min':  lb.get(f'monthlyLoad{name}TargetMin'),
        'max':  lb.get(f'monthlyLoad{name}TargetMax'),
    }


_STATUS_HISTORY_MAX_WORKERS = 10  # bounded so a 28-day fetch doesn't fire 28 requests at once


def get_training_status_daily_history(days: int = 28) -> list[dict]:
    """
    Daily training-status snapshots for the last `days` days (oldest first) —
    the status Garmin reported as of each day. Garmin has no batch/range
    endpoint for this, so days are fetched concurrently on a bounded pool
    (mirrors tools/trends.py's per-day metric fetch). Powers the Today tab's
    training-status history bar (issue 92).
    """
    today = local_today()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]

    def fetch_one(d):
        try:
            return d, get_training_status(d).get('status')
        except Exception:
            return d, None

    with ThreadPoolExecutor(max_workers=_STATUS_HISTORY_MAX_WORKERS) as pool:
        results = dict(pool.map(fetch_one, dates))

    return [{'date': d, 'status': results[d]} for d in dates]


def get_daily_health(date: str) -> dict:
    """
    Get a daily health snapshot for a given date — resting/max/min heart
    rate, all-day stress zones (avg/max level and time-in-zone minutes),
    body battery charged/drained, and respiration rate (waking/sleep
    averages and range).

    Args:
        date: Date string in YYYY-MM-DD format, or 'today' / 'yesterday'
    """
    date = resolve_date(date)

    client = get_client()

    hr_raw      = client.get_heart_rates(date) or {}
    stress_raw  = client.get_all_day_stress(date) or {}
    summary_raw = client.get_user_summary(date) or {}
    bb_raw      = client.get_body_battery(date) or []
    resp_raw    = client.get_respiration_data(date) or {}

    def secs_to_min(secs):
        return round(secs / 60, 1) if secs is not None else None

    # The dailyHeartRate feed can come back without min/max (seen for older
    # dates) while the daily user summary still carries them, so fall back to
    # the summary per field — same approach as the stress levels below.
    def hr_field(key):
        value = hr_raw.get(key)
        return value if value is not None else summary_raw.get(key)

    heart_rate = {
        'resting_hr':              hr_field('restingHeartRate'),
        'max_hr':                  hr_field('maxHeartRate'),
        'min_hr':                  hr_field('minHeartRate'),
        'seven_day_avg_resting_hr': hr_field('lastSevenDaysAvgRestingHeartRate'),
    }

    # The per-zone stress durations live on the daily user summary, not on the
    # dailyStress feed (which only carries the chart values and avg/max levels).
    # Pulling them from get_all_day_stress always yielded None, so the dashboard
    # stress breakdown showed em dashes. Read durations from the user summary.
    stress = {
        'avg_stress':           stress_raw.get('avgStressLevel')
                                if stress_raw.get('avgStressLevel') is not None
                                else summary_raw.get('averageStressLevel'),
        'max_stress':           stress_raw.get('maxStressLevel')
                                if stress_raw.get('maxStressLevel') is not None
                                else summary_raw.get('maxStressLevel'),
        'rest_stress_mins':     secs_to_min(summary_raw.get('restStressDuration')),
        'low_stress_mins':      secs_to_min(summary_raw.get('lowStressDuration')),
        'medium_stress_mins':   secs_to_min(summary_raw.get('mediumStressDuration')),
        'high_stress_mins':     secs_to_min(summary_raw.get('highStressDuration')),
    }

    bb = bb_raw[0] if bb_raw else {}
    body_battery = {
        'charged': bb.get('charged'),
        'drained': bb.get('drained'),
    }

    respiration = {
        'avg_waking': resp_raw.get('avgWakingRespirationValue'),
        'avg_sleep':  resp_raw.get('avgSleepRespirationValue'),
        'highest':    resp_raw.get('highestRespirationValue'),
        'lowest':     resp_raw.get('lowestRespirationValue'),
    }

    return {
        'date':         date,
        'heart_rate':   heart_rate,
        'stress':       stress,
        'body_battery': body_battery,
        'respiration':  respiration,
    }


def get_training_readiness(date: str) -> dict:
    """
    Get training readiness for a given date — score, recovery status, and
    feedback phrases, plus the morning readiness snapshot.

    Args:
        date: Date string in YYYY-MM-DD format, or 'today' / 'yesterday'
    """
    date = resolve_date(date)

    client = get_client()

    tr_raw  = client.get_training_readiness(date) or []
    mtr_raw = client.get_morning_training_readiness(date) or {}

    # Training readiness response is a list ordered most-recent first.
    tr = tr_raw[0] if tr_raw else {}

    readiness = {
        'score':                         tr.get('score'),
        'level':                         tr.get('level'),
        'feedback_long':                 tr.get('feedbackLong'),
        'feedback_short':                tr.get('feedbackShort'),
        'sleep_score':                   tr.get('sleepScore'),
        'sleep_score_factor_percent':    tr.get('sleepScoreFactorPercent'),
        'sleep_score_factor_feedback':   tr.get('sleepScoreFactorFeedback'),
        'recovery_time':                 tr.get('recoveryTime'),
        'recovery_time_factor_percent':  tr.get('recoveryTimeFactorPercent'),
        'recovery_time_factor_feedback': tr.get('recoveryTimeFactorFeedback'),
        'acwr_factor_percent':           tr.get('acwrFactorPercent'),
        'acwr_factor_feedback':          tr.get('acwrFactorFeedback'),
        'acute_load':                    tr.get('acuteLoad'),
        'stress_history_factor_percent': tr.get('stressHistoryFactorPercent'),
        'stress_history_factor_feedback': tr.get('stressHistoryFactorFeedback'),
        'hrv_factor_percent':            tr.get('hrvFactorPercent'),
        'hrv_factor_feedback':           tr.get('hrvFactorFeedback'),
        'hrv_weekly_average':            tr.get('hrvWeeklyAverage'),
        'sleep_history_factor_percent':  tr.get('sleepHistoryFactorPercent'),
        'sleep_history_factor_feedback': tr.get('sleepHistoryFactorFeedback'),
        'valid_sleep':                   tr.get('validSleep'),
        'input_context':                 tr.get('inputContext'),
        'recovery_time_change_phrase':   tr.get('recoveryTimeChangePhrase'),
        'timestamp_local':               tr.get('timestampLocal'),
    }

    morning = {
        'score':                       mtr_raw.get('score'),
        'level':                       mtr_raw.get('level'),
        'feedback_long':               mtr_raw.get('feedbackLong'),
        'feedback_short':              mtr_raw.get('feedbackShort'),
        'sleep_score':                 mtr_raw.get('sleepScore'),
        'recovery_time':               mtr_raw.get('recoveryTime'),
        'valid_sleep':                 mtr_raw.get('validSleep'),
        'recovery_time_change_phrase': mtr_raw.get('recoveryTimeChangePhrase'),
        'timestamp_local':             mtr_raw.get('timestampLocal'),
    }

    return {
        'date':       date,
        'readiness':  readiness,
        'morning':    morning,
    }


def get_body_composition(start_date: str, end_date: str) -> dict:
    """
    Get weigh-ins / body-composition entries between two dates (inclusive).

    Args:
        start_date: Start date in YYYY-MM-DD format, or 'today' / 'yesterday'
        end_date:   End date in YYYY-MM-DD format, or 'today' / 'yesterday'
    """
    client = get_client()
    return client.get_body_composition(
        resolve_date(start_date), resolve_date(end_date)
    )


def add_body_composition(
    timestamp: str,
    weight_kg: float,
    percent_fat: float | None = None,
    bmi: float | None = None,
    percent_hydration: float | None = None,
    muscle_mass_kg: float | None = None,
    bone_mass_kg: float | None = None,
) -> dict:
    """
    Add ONE weigh-in at the given ISO timestamp (past timestamps are fine,
    for backfilling). Only the optional fields that are not None are sent.
    """
    # Library parameter names differ: weight, muscle_mass, bone_mass (all kg).
    kwargs = {
        'percent_fat': percent_fat,
        'bmi': bmi,
        'percent_hydration': percent_hydration,
        'muscle_mass': muscle_mass_kg,
        'bone_mass': bone_mass_kg,
    }
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    client = get_client()
    return client.add_body_composition(timestamp, weight_kg, **kwargs)
