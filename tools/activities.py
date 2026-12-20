# tools/activities.py
import base64
import calendar
import io
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from collections import Counter
from garminconnect import Garmin
from garmin_client import get_client
from tools.profile import get_athlete_profile, get_activity_gear
from tools.best_efforts import activity_efforts
from datetime import date, datetime, timedelta, timezone
from tools.local_time import local_today

logger = logging.getLogger(__name__)

# ── HELPERS ──────────────────────────────────────────────────────────────────

def _fmt_pace(speed_ms: float) -> str | None:
    """Convert m/s to MM:SS min/km string."""
    if not speed_ms or speed_ms <= 0:
        return None
    pace_secs = 1000 / speed_ms
    m = int(pace_secs // 60)
    s = int(pace_secs % 60)
    return f"{m}:{s:02d}"

def _fmt_pace_100m(distance_m: float, duration_s: float) -> str | None:
    """Convert a set's distance/duration to a MM:SS per-100m pace string."""
    if not distance_m or distance_m <= 0 or not duration_s or duration_s <= 0:
        return None
    pace_secs = duration_s / (distance_m / 100)
    m = int(pace_secs // 60)
    s = int(round(pace_secs % 60))
    if s == 60:
        m += 1
        s = 0
    return f"{m}:{s:02d}"

def _label_pace(pace: str | None, unit: str) -> str | None:
    """Append an explicit pace unit (e.g. '/km', '/100m') to a MM:SS pace string
    so downstream consumers can't misread the magnitude. None passes through."""
    if pace is None:
        return None
    return f"{pace}{unit}"

def _months_ago(d: date, months: int) -> date:
    """Return the date `months` calendar months before `d`, clamping the day to
    the last valid day of the target month (e.g. Mar 31 - 1 month -> Feb 28)."""
    month_index = d.month - 1 - months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)

def _fmt_time(secs: float) -> str | None:
    """Convert seconds to M:SS.s string."""
    if not secs:
        return None
    m = int(secs // 60)
    s = secs % 60
    return f"{m}:{s:04.1f}"

# ── EXTRACTION ────────────────────────────────────────────────────────────────

def _extract_activity_summary(activity: dict) -> dict:
    """Extract a sport-aware activity summary from a raw Garmin activity."""
    summary = activity['summaryDTO']
    sport = activity['activityTypeDTO']['typeKey']

    base = {
        'id':                    activity['activityId'],
        'name':                  activity['activityName'],
        'type':                  sport,
        'date':                  summary['startTimeLocal'],
        'location':              activity.get('locationName'),
        'distance_km':           round((summary.get('distance') or 0) / 1000, 2),
        'duration_min':          round((summary.get('duration') or 0) / 60, 1),
        'elevation_gain_m':      summary.get('elevationGain'),
        'avg_hr':                summary.get('averageHR'),
        'max_hr':                summary.get('maxHR'),
        'calories':              summary.get('calories'),
        'training_effect':       round(summary.get('trainingEffect') or 0, 1),
        'training_load':         round(summary.get('activityTrainingLoad') or 0, 1),
        'training_effect_label': summary.get('trainingEffectLabel'),
        'avg_respiration':       round(summary.get('avgRespirationRate') or 0, 1),
        'stamina_end':           summary.get('endPotentialStamina'),
    }

    if sport in ('road_biking', 'cycling', 'indoor_cycling'):
        base.update({
            'avg_speed_kph':    round((summary.get('averageSpeed') or 0) * 3.6, 1),
            'avg_power':        summary.get('averagePower'),
            'normalized_power': summary.get('normalizedPower'),
            'tss':              round(summary.get('trainingStressScore') or 0, 1),
            'intensity_factor': round(summary.get('intensityFactor') or 0, 2),
            'ftp':              summary.get('functionalThresholdPower'),
            'avg_cadence':      summary.get('averageBikeCadence'),
            'seated_time_min':  round((summary.get('seatedTime') or 0) / 60, 1),
        })

    elif sport == 'running':
        avg_speed = summary.get('averageSpeed') or 0
        gap_speed = summary.get('avgGradeAdjustedSpeed') or 0
        base.update({
            'avg_pace_min_km':          _fmt_pace(avg_speed),
            'grade_adjusted_pace':      _fmt_pace(gap_speed),
            'avg_power':                summary.get('averagePower'),
            'normalized_power':         summary.get('normalizedPower'),
            'avg_cadence':              round(summary.get('averageRunCadence') or 0),
            'ground_contact_ms':        round(summary.get('groundContactTime') or 0, 1),
            'stride_length_cm':         round(summary.get('strideLength') or 0, 1),
            'vertical_oscillation_cm':  round(summary.get('verticalOscillation') or 0, 2),
            'vertical_ratio':           round(summary.get('verticalRatio') or 0, 2),
            'rpe':                      summary.get('directWorkoutRpe'),
            'body_battery_change':      summary.get('differenceBodyBattery'),
        })

    elif sport == 'lap_swimming':
        pool_length = summary.get('poolLength') or 0
        active_lengths = summary.get('numberOfActiveLengths') or 0
        base.update({
            'pool_length_m':            pool_length,
            'active_lengths':           active_lengths,
            'active_distance_km':       round((pool_length * active_lengths) / 1000, 2),
            'moving_duration_min':      round((summary.get('movingDuration') or 0) / 60, 1),
            'avg_cadence':              summary.get('averageSwimCadence'),
            'avg_strokes_per_length':   round(summary.get('averageStrokes') or 0, 1),
            'swolf':                    summary.get('averageSWOLF'),
            'total_strokes':            summary.get('totalNumberOfStrokes'),
            'anaerobic_training_effect':round(summary.get('anaerobicTrainingEffect') or 0, 1),
            'rpe':                      summary.get('directWorkoutRpe'),
        })

    return base


def _is_bike_sport(sport: str) -> bool:
    """True for any cycling type, incl. virtual_ride (Rouvy/Zwift), which has no 'bik'/'cycl'."""
    return 'bik' in sport or 'cycl' in sport or 'ride' in sport


def _extract_length(length: dict) -> dict:
    """One pool length within a swim lap (all fields optional in Garmin's payload)."""
    distance = length.get('distance') or 0
    duration = length.get('duration') or 0
    return {
        'length':     length.get('lengthIndex'),
        'distance_m': distance,
        'time':       _fmt_time(duration),
        'pace':       _label_pace(_fmt_pace_100m(distance, duration), '/100m'),
        'strokes':    length.get('totalNumberOfStrokes'),
        'swolf':      length.get('averageSWOLF'),
        'stroke':     length.get('swimStroke'),
        'avg_hr':     length.get('averageHR'),
    }


def _extract_laps(laps_data: dict, weight_kg: float, sport: str = '') -> list[dict]:
    """Extract per-lap data from Garmin splits response.

    Pace is unit-labelled to avoid ambiguity: swim laps report per-100m pace
    (e.g. '2:16/100m'), everything else reports per-km pace (e.g. '5:30/km').
    """
    is_swim = 'swim' in sport
    is_bike = _is_bike_sport(sport)
    rows = []
    interval_counter = 0
    cumulative_secs = 0

    for lap in laps_data['lapDTOs']:
        intensity = lap.get('intensityType', '')
        distance = lap.get('distance') or 0
        duration = lap.get('duration') or 0
        moving_duration = lap.get('movingDuration') or 0
        avg_speed = lap.get('averageSpeed') or 0
        avg_moving_speed = lap.get('averageMovingSpeed') or 0
        gap_speed = lap.get('avgGradeAdjustedSpeed') or 0
        avg_power = lap.get('averagePower') or 0
        # Bike laps carry averageBikeCadence; averageRunCadence is absent there.
        cadence = lap.get('averageBikeCadence' if is_bike else 'averageRunCadence')
        cumulative_secs += duration

        if intensity == 'ACTIVE':
            interval_counter += 1
            interval_label = str(interval_counter)
        else:
            interval_label = ''

        if is_swim:
            avg_pace = _label_pace(_fmt_pace_100m(distance, duration), '/100m')
            avg_moving_pace = _label_pace(
                _fmt_pace_100m(distance, moving_duration or duration), '/100m')
        else:
            avg_pace = _label_pace(_fmt_pace(avg_speed), '/km')
            avg_moving_pace = _label_pace(_fmt_pace(avg_moving_speed), '/km')

        row = {
            'interval':              interval_label,
            'step_type':             intensity.replace('_', ' ').title(),
            'lap':                   lap.get('lapIndex'),
            'time':                  _fmt_time(duration),
            'cumulative_time':       _fmt_time(cumulative_secs),
            'distance_km':           round(distance / 1000, 2),
            'avg_pace':              avg_pace,
            'avg_gap':               _label_pace(_fmt_pace(gap_speed), '/km'),
            'moving_time':           _fmt_time(moving_duration),
            'avg_moving_pace':       avg_moving_pace,
            'avg_hr':                lap.get('averageHR'),
            'max_hr':                lap.get('maxHR'),
            'avg_cadence':           round(cadence or 0),
            'avg_power_w':           avg_power,
            'normalized_power_w':    lap.get('normalizedPower'),
            'max_power_w':           lap.get('maxPower'),
            'avg_w_per_kg':          round(avg_power / weight_kg, 2) if avg_power else None,
            'gct_ms':                round(lap.get('groundContactTime') or 0, 1),
            'stride_length_m':       round((lap.get('strideLength') or 0) / 100, 2),
            'vert_oscillation_cm':   round(lap.get('verticalOscillation') or 0, 1),
            'vert_ratio':            round(lap.get('verticalRatio') or 0, 1),
            'elevation_gain_m':      lap.get('elevationGain'),
            'avg_respiration':       round(lap.get('avgRespirationRate') or 0, 1),
            'avg_temp_c':            lap.get('averageTemperature'),
            'calories':              lap.get('calories'),
            'compliance_score':      lap.get('directWorkoutComplianceScore'),
        }
        if is_swim and lap.get('lengthDTOs'):
            row['lengths'] = [_extract_length(x) for x in lap['lengthDTOs']]
        rows.append(row)

    return rows


_PHASE_ORDER = ['Warmup', 'Active', 'Recovery', 'Rest', 'Cooldown']

def _phase_label(raw_type: str) -> str:
    """Strip the 'INTERVAL_' prefix and title-case (e.g. INTERVAL_ACTIVE -> 'Active')."""
    return raw_type.removeprefix('INTERVAL_').replace('_', ' ').title()


def _extract_intervals(typed_splits: dict | None, weight_kg: float) -> list[dict]:
    """Extract structured-workout phase segments (warmup/active/recovery/rest/
    cooldown) from Garmin typed-splits response, dropping the auto-detected
    movement-type entries (running/walking/standing) that are already covered
    by lap data.
    """
    if not typed_splits:
        return []

    rows = []
    rep_counter = 0

    for split in typed_splits.get('splits') or []:
        raw_type = split.get('type') or ''
        if not raw_type.startswith('INTERVAL_'):
            continue

        phase = _phase_label(raw_type)
        distance = split.get('distance') or 0
        avg_power = split.get('averagePower') or 0

        if phase == 'Active':
            rep_counter += 1
            rep = rep_counter
        else:
            rep = None

        rows.append({
            'phase':                 phase,
            'rep':                   rep,
            'distance_km':           round(distance / 1000, 2),
            'time':                  _fmt_time(split.get('duration')),
            'avg_pace':              _label_pace(_fmt_pace(split.get('averageSpeed') or 0), '/km'),
            'avg_gap':               _label_pace(_fmt_pace(split.get('avgGradeAdjustedSpeed') or 0), '/km'),
            'avg_hr':                split.get('averageHR'),
            'max_hr':                split.get('maxHR'),
            'avg_cadence':           round(split.get('averageRunCadence') or 0),
            'avg_power_w':           avg_power,
            'normalized_power_w':    split.get('normalizedPower'),
            'max_power_w':           split.get('maxPower'),
            'avg_w_per_kg':          round(avg_power / weight_kg, 2) if avg_power else None,
            'gct_ms':                round(split.get('groundContactTime') or 0, 1),
            'stride_length_m':       round((split.get('strideLength') or 0) / 100, 2),
            'vert_oscillation_cm':   round(split.get('verticalOscillation') or 0, 1),
            'vert_ratio':            round(split.get('verticalRatio') or 0, 1),
            'elevation_gain_m':      split.get('elevationGain'),
            'calories':              split.get('calories'),
            'lap_indexes':           split.get('lapIndexes'),
        })

    return rows


def _extract_interval_summary(split_summaries: dict | None) -> list[dict]:
    """Extract per-phase aggregated totals/averages from Garmin split-summaries
    response, dropping auto-detected movement-type rollups.
    """
    if not split_summaries:
        return []

    rows = []
    for summary in split_summaries.get('splitSummaries') or []:
        raw_type = summary.get('splitType') or ''
        if not raw_type.startswith('INTERVAL_'):
            continue

        phase = _phase_label(raw_type)
        distance = summary.get('distance') or 0

        rows.append({
            'phase':              phase,
            'reps':               summary.get('noOfSplits'),
            'total_distance_km':  round(distance / 1000, 2),
            'total_time':         _fmt_time(summary.get('duration')),
            'avg_pace':           _label_pace(_fmt_pace(summary.get('averageSpeed') or 0), '/km'),
            'avg_hr':             summary.get('averageHR'),
            'max_hr':             summary.get('maxHR'),
            'avg_power_w':        summary.get('averagePower'),
            'normalized_power_w': summary.get('normalizedPower'),
            'max_power_w':        summary.get('maxPower'),
            'avg_cadence':        round(summary.get('averageRunCadence') or 0),
            'elevation_gain_m':   summary.get('elevationGain'),
        })

    rows.sort(key=lambda r: _PHASE_ORDER.index(r['phase']) if r['phase'] in _PHASE_ORDER else len(_PHASE_ORDER))
    return rows


def _extract_hr_zones(hr_zones_data: list, total_duration_secs: float) -> list[dict]:
    """Extract HR zone breakdown with time and percentage.

    Defensive about a zone entry's shape rather than indexing straight into
    it: Garmin's hrTimeInZones response has been observed to omit
    zoneNumber/zoneLowBoundary on some activities (sport-specific — a
    custom HR zone profile configured for one sport but not another seems
    to be involved), and one malformed/missing entry raising here used to
    take down the whole activity-detail sync for that activity (see
    get_activity_detail_row, which now also isolates this call so a zone
    shape it's never seen before can't do that again).
    """
    zones = []
    for z in (hr_zones_data or []):
        if not isinstance(z, dict):
            continue
        zone_number = z.get('zoneNumber')
        low_boundary = z.get('zoneLowBoundary')
        if zone_number is None or low_boundary is None:
            continue
        secs = z.get('secsInZone') or 0
        zones.append({
            'zone':      zone_number,
            'min_hr':    low_boundary,
            'time_min':  round(secs / 60, 1),
            'pct_time':  round(secs / total_duration_secs * 100, 1) if total_duration_secs else None,
        })
    return zones


def _f_to_c(f) -> float | None:
    """Convert Fahrenheit to Celsius, rounded to 1 decimal."""
    if f is None:
        return None
    return round((f - 32) * 5 / 9, 1)


def _extract_weather(weather_raw: dict | None) -> dict | None:
    """Extract and normalise activity weather data, converting temps to Celsius."""
    if not weather_raw:
        return None
    station = (weather_raw.get('weatherStationDTO') or {})
    weather_type = (weather_raw.get('weatherTypeDTO') or {})
    return {
        'temp_c':                 _f_to_c(weather_raw.get('temp')),
        'apparent_temp_c':        _f_to_c(weather_raw.get('apparentTemp')),
        'dew_point_c':            _f_to_c(weather_raw.get('dewPoint')),
        'humidity_pct':           weather_raw.get('relativeHumidity'),
        'wind_speed':             weather_raw.get('windSpeed'),
        'wind_gust':              weather_raw.get('windGust'),
        'wind_direction':         weather_raw.get('windDirection'),
        'wind_direction_compass': weather_raw.get('windDirectionCompassPoint'),
        'conditions':             weather_type.get('desc'),
        'weather_station':        station.get('name'),
    }


# ── MULTISPORT ────────────────────────────────────────────────────────────────

def _is_transition(sport: str) -> bool:
    """True for a multisport transition leg (Garmin uses 'transition_v2', and
    'transition' on older activities)."""
    return sport.startswith('transition')


def _discipline_label(sport: str) -> str:
    """Short human label for a sub-activity sport ('road_biking' -> 'Bike')."""
    if 'swim' in sport:
        return 'Swim'
    if _is_bike_sport(sport):
        return 'Bike'
    if 'run' in sport:
        return 'Run'
    return sport.replace('_', ' ').title() or 'Unknown'


def _child_activity_ids(activity: dict) -> list[int]:
    """Ordered child activity IDs of a multisport parent (empty when there are
    none). Garmin nests them under metadataDTO.childIds."""
    meta = activity.get('metadataDTO') or {}
    raw = meta.get('childIds') or activity.get('childIds') or []
    ids = []
    for child in raw:
        if isinstance(child, dict):
            child = child.get('activityId')
        try:
            ids.append(int(child))
        except (TypeError, ValueError):
            continue
    return ids


def _is_multisport(activity: dict) -> bool:
    """True when the activity is a multisport parent (triathlon, duathlon, …)."""
    return bool(
        activity.get('isMultiSportParent')
        or (activity.get('activityTypeDTO') or {}).get('typeKey') == 'multi_sport'
        or _child_activity_ids(activity)
    )


def _name_sub_activities(sports: list[str]) -> list[str]:
    """Assign a display name to each leg, in order: transitions become T1/T2/…,
    disciplines get their short label, numbered only when the same discipline
    appears more than once (e.g. a duathlon's 'Run 1' and 'Run 2')."""
    labels = [None if _is_transition(s) else _discipline_label(s) for s in sports]
    counts = Counter(l for l in labels if l is not None)

    names = []
    transitions = 0
    seen: Counter[str] = Counter()
    for label in labels:
        if label is None:
            transitions += 1
            names.append(f"T{transitions}")
        elif counts[label] > 1:
            seen[label] += 1
            names.append(f"{label} {seen[label]}")
        else:
            names.append(label)
    return names


def _extract_sub_activity(activity: dict, laps_raw: dict | None,
                          weight_kg: float, name: str) -> dict:
    """Extract a discipline-aware summary for one leg of a multisport activity.

    Transitions carry only timing data; swim/bike/run legs additionally get the
    pace or power metrics that matter for that discipline, plus their laps.
    """
    summary = activity.get('summaryDTO') or {}
    sport = (activity.get('activityTypeDTO') or {}).get('typeKey') or ''
    distance_m = summary.get('distance') or 0
    duration_s = summary.get('duration') or 0

    sub = {
        'activity_id': activity.get('activityId'),
        'type':        sport,
        'name':        name,
        'start_time':  summary.get('startTimeLocal'),
        'duration_s':  round(duration_s, 1),
        'distance_m':  round(distance_m, 1),
        'avg_hr':      summary.get('averageHR'),
        'max_hr':      summary.get('maxHR'),
        'calories':    summary.get('calories'),
    }

    if _is_transition(sport):
        return sub

    sub.update({
        'distance_km':       round(distance_m / 1000, 2),
        'moving_duration_s': round(summary.get('movingDuration') or 0, 1),
        'elevation_gain_m':  summary.get('elevationGain'),
    })

    if 'swim' in sport:
        sub.update({
            'pace_per_100m':      _fmt_pace_100m(distance_m, duration_s),
            'avg_swolf':          summary.get('averageSWOLF'),
            'avg_stroke_cadence': summary.get('averageSwimCadence'),
            'total_strokes':      summary.get('totalNumberOfStrokes'),
        })
    elif _is_bike_sport(sport):
        sub.update({
            'avg_speed_kmh':    round((summary.get('averageSpeed') or 0) * 3.6, 1),
            'avg_power':        summary.get('averagePower'),
            'normalized_power': summary.get('normalizedPower'),
            'avg_cadence':      summary.get('averageBikeCadence'),
        })
    else:
        cadence = summary.get('averageRunCadence')
        sub.update({
            'pace_per_km':          _fmt_pace(summary.get('averageSpeed') or 0),
            'grade_adjusted_pace':  _fmt_pace(summary.get('avgGradeAdjustedSpeed') or 0),
            'avg_power':            summary.get('averagePower'),
            'normalized_power':     summary.get('normalizedPower'),
            'avg_cadence':          round(cadence) if cadence else None,
        })

    has_laps = bool((laps_raw or {}).get('lapDTOs'))
    sub['laps'] = _extract_laps(laps_raw, weight_kg, sport) if has_laps else []
    return sub


def _merge_gear(parent_gear: list[dict], subs: list[dict]) -> list[dict]:
    """Union of the parent's gear and every leg's, deduped by uuid, in order.

    Garmin hangs gear off the individual legs of a multisport activity, so the
    parent's own list comes back empty — roll the legs up so the top level
    still answers "what did I wear for this race?".
    """
    merged = list(parent_gear)
    seen = {g.get('uuid') for g in merged}

    for sub in subs:
        for g in sub.get('gear') or []:
            if g.get('uuid') not in seen:
                seen.add(g.get('uuid'))
                merged.append(g)

    return merged


def _fetch_sub_activities(child_ids: list[int], weight_kg: float) -> list[dict]:
    """Fetch and extract each leg of a multisport activity, in race order.

    A child that can't be fetched is skipped rather than failing the whole
    activity — a partial breakdown beats none.
    """
    client = get_client()

    children = []
    for child_id in child_ids:
        try:
            children.append(client.get_activity(child_id))
        except Exception:
            continue

    sports = [(c.get('activityTypeDTO') or {}).get('typeKey') or '' for c in children]
    names = _name_sub_activities(sports)

    subs = []
    for child, sport, name in zip(children, sports, names):
        child_id = child.get('activityId')
        laps_raw = None
        gear = []
        # Transitions have a single meaningless lap and never carry gear —
        # skip both requests for them.
        if child_id is not None and not _is_transition(sport):
            try:
                laps_raw = client.get_activity_splits(child_id)
            except Exception:
                laps_raw = None
            gear = get_activity_gear(child_id)

        sub = _extract_sub_activity(child, laps_raw, weight_kg, name)
        if not _is_transition(sport):
            sub['gear'] = gear
        subs.append(sub)

    return subs


def get_multisport_leg_distance_for_gear(activity_id: int, gear_uuid: str) -> float | None:
    """The distance (km) of whichever leg of a multisport activity used the
    given gear uuid, or None when the activity isn't multisport or none of
    its legs used that gear.

    Garmin hangs gear off the individual legs of a multisport activity, not
    the parent (see get_activity's docstring), so a plain get_activity_gear
    call against the parent id always misses it — this exists for callers
    (the gear tracker's backdated-service distance reconstruction) that need
    to know if/how much a specific piece of gear was used, without paying for
    get_activity's full detail fetch (laps, HR zones, weather, splits, ...)
    which this has no use for. Only the matching leg's own raw distance is
    fetched — one client.get_activity(child_id) call, and only for the leg
    that turns out to match.
    """
    client = get_client()
    try:
        parent_raw = client.get_activity(activity_id)
    except Exception:
        return None

    child_ids = _child_activity_ids(parent_raw)
    if not child_ids:
        return None

    for child_id in child_ids:
        gear_uuids = {g.get('uuid') for g in get_activity_gear(child_id)}
        if gear_uuid not in gear_uuids:
            continue
        try:
            child_raw = client.get_activity(child_id)
        except Exception:
            continue
        distance_m = (child_raw.get('summaryDTO') or {}).get('distance') or 0
        return round(distance_m / 1000, 2)

    return None


# ── ACTIVITY-DETAIL PAGE PAYLOAD (activity_details.detail / .route) ────────────

_MPH_TO_KPH = 1.60934
_PAUSE_GAP_SEC = 8  # a recording gap at least this long is treated as a pause


def _mph_to_kph(mph) -> float | None:
    if mph is None:
        return None
    return round(mph * _MPH_TO_KPH, 1)


def _extract_detail_weather(weather_raw: dict | None) -> dict | None:
    """Weather shape for the activity-detail page: temp/humidity/wind/conditions
    only — the richer set (dew point, station, gust) lives in get_activity()."""
    if not weather_raw:
        return None
    weather_type = weather_raw.get('weatherTypeDTO') or {}
    return {
        'temp_c':       _f_to_c(weather_raw.get('temp')),
        'humidity_pct': weather_raw.get('relativeHumidity'),
        'wind_kph':     _mph_to_kph(weather_raw.get('windSpeed')),
        'wind_dir':     weather_raw.get('windDirectionCompassPoint'),
        'conditions':   weather_type.get('desc'),
    }


def _extract_detail_laps(laps_raw: dict | None) -> list[dict]:
    """Per-lap rows shaped for chart rendering (cumulative + raw per-lap
    distance, raw seconds/speed) rather than the display-formatted rows
    _extract_laps produces for the text views.

    'distance_m' is the lap's own (non-cumulative) distance — for a pool
    swim, a rest lap carries 0 here even as 'cum_km' keeps climbing from the
    lengths around it, which is what tells a rest lap apart from a swum one.
    """
    if not laps_raw:
        return []
    rows = []
    cum_m = 0.0
    for lap in laps_raw.get('lapDTOs') or []:
        distance = lap.get('distance') or 0
        cum_m += distance
        avg_speed = lap.get('averageSpeed') or 0
        rows.append({
            'lap_num':     lap.get('lapIndex'),
            'distance_m':  round(distance, 1),
            'cum_km':      round(cum_m / 1000, 2),
            'avg_hr':      lap.get('averageHR'),
            'max_hr':      lap.get('maxHR'),
            'avg_power':   lap.get('averagePower'),
            'max_power':   lap.get('maxPower'),
            'duration_sec': round(lap.get('duration') or 0, 1),
            'speed_kph':   round(avg_speed * 3.6, 1) if avg_speed else None,
        })
    return rows


def _extract_route(details_raw: dict | None) -> list[dict] | None:
    """GPS polyline as {lat, lon, elevation_m, distance_km} points, or None
    for indoor/no-GPS activities (Garmin returns no geoPolylineDTO)."""
    polyline = ((details_raw or {}).get('geoPolylineDTO') or {}).get('polyline') or []
    if not polyline:
        return None
    route = []
    for pt in polyline:
        lat, lon = pt.get('lat'), pt.get('lon')
        if lat is None or lon is None:
            continue
        route.append({
            'lat':          lat,
            'lon':          lon,
            'elevation_m':  pt.get('altitude'),
            'distance_km':  round((pt.get('distance') or 0) / 1000, 2),
        })
    return route or None


def _extract_series_and_pauses(
    details_raw: dict | None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """HR/power time series plus shared pause boundaries, from Garmin's
    per-sample activityDetailMetrics.

    Garmin doesn't return an explicit pause list — recording simply stops
    while the activity is paused, so a gap between consecutive samples wider
    than _PAUSE_GAP_SEC *is* the pause. Both series share one pause list
    since they're sampled off the same timeline.
    """
    descriptors = (details_raw or {}).get('metricDescriptors') or []
    samples = (details_raw or {}).get('activityDetailMetrics') or []
    if not descriptors or not samples:
        return [], [], []

    index_by_key = {d.get('key'): d.get('metricsIndex') for d in descriptors}
    ts_idx = index_by_key.get('directTimestamp')
    hr_idx = index_by_key.get('directHeartRate')
    power_idx = index_by_key.get('directPower')
    if ts_idx is None:
        return [], [], []

    hr_series, power_series, pauses = [], [], []
    first_ts = None
    prev_ts = prev_offset = None

    for sample in samples:
        values = sample.get('metrics') or []
        if ts_idx >= len(values) or values[ts_idx] is None:
            continue
        ts = values[ts_idx]
        if first_ts is None:
            first_ts = ts
        offset = round((ts - first_ts) / 1000, 1)

        if prev_ts is not None and (ts - prev_ts) / 1000 > _PAUSE_GAP_SEC:
            pauses.append({'start_sec': prev_offset, 'end_sec': offset})

        if hr_idx is not None and hr_idx < len(values) and values[hr_idx] is not None:
            hr_series.append({'t_offset_sec': offset, 'value': values[hr_idx]})
        if power_idx is not None and power_idx < len(values) and values[power_idx] is not None:
            power_series.append({'t_offset_sec': offset, 'value': values[power_idx]})

        prev_ts, prev_offset = ts, offset

    return hr_series, power_series, pauses


_TRANSIENT_RETRY_DELAY_SEC = 10
_STATUS_RE = re.compile(r"(?:API Error |error \()(\d{3})")


def _is_transient(exc: Exception) -> bool:
    """A Garmin server-side failure worth retrying (5xx, timeouts, dropped
    connections) — as opposed to a 4xx, which means there is no such data."""
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if status is None:
        m = _STATUS_RE.search(str(exc))
        status = int(m.group(1)) if m else None
    return status is None or status >= 500


def _fetch_detail_part(fetch, activity_id: int):
    """One required part of an activity's detail: retried once after a pause
    on a transient Garmin failure, re-raised if it fails again; None when
    Garmin says the activity has no such data (4xx)."""
    for attempt in (1, 2):
        try:
            return fetch(activity_id)
        except Exception as e:
            if not _is_transient(e):
                return None
            if attempt == 2:
                raise
            logger.warning(f"{fetch.__name__}({activity_id}) failed, retrying in "
                           f"{_TRANSIENT_RETRY_DELAY_SEC}s: {str(e)[:120]}")
            time.sleep(_TRANSIENT_RETRY_DELAY_SEC)


def get_activity_detail_row(activity_id: int) -> tuple[dict, list[dict] | None]:
    """Build the (detail, route) JSONB payloads stored in activity_details for
    the activity-detail page. Everything already covered by columns on
    `activities` (name, date, distance, avg HR, training load) is left out.

    Returns:
        detail: dict with duration/elevation/calories/speed/power/FTP,
            training effect, weather, HR zones, HR/power series with shared
            pause gaps, laps, gear, and — for a multisport parent — a
            'sub_activities' breakdown (see get_activity()'s docstring).
        route: list of {lat, lon, elevation_m, distance_km} points, or None
            for indoor/no-GPS activities.
    """
    client = get_client()

    activity_raw = client.get_activity(activity_id)
    summary = activity_raw.get('summaryDTO') or {}

    # Laps and the per-sample details carry most of the page (charts, route,
    # best efforts). A Garmin outage on either aborts this activity rather
    # than storing a row without them — that would overwrite a good row on
    # an --overwrite run, and the next run retries a missing one anyway.
    laps_raw = _fetch_detail_part(client.get_activity_splits, activity_id)
    try:
        weather_raw = client.get_activity_weather(activity_id)
    except Exception:
        weather_raw = None
    details_raw = _fetch_detail_part(client.get_activity_details, activity_id)
    # Isolated from the fetch through the extraction: Garmin's hrTimeInZones
    # response has been observed to vary by activity (see _extract_hr_zones'
    # docstring) — either half of this failing degrades to "no HR zones"
    # rather than aborting the whole detail row (get_activity_ids_needing_detail
    # would otherwise keep retrying this activity forever, or --overwrite
    # would silently leave a stale row in place for it).
    try:
        hr_zones_raw = client.get_activity_hr_in_timezones(activity_id)
        hr_zones = _extract_hr_zones(hr_zones_raw, summary.get('duration') or 0)
    except Exception:
        logger.warning(f"HR zones unavailable for activity {activity_id}", exc_info=True)
        hr_zones = []

    hr_series, power_series, pauses = _extract_series_and_pauses(details_raw)
    sport = (activity_raw.get('activityTypeDTO') or {}).get('typeKey')
    try:
        best_efforts = activity_efforts(sport, details_raw, laps_raw, power_series)
    except Exception:
        logger.warning(f"Best efforts unavailable for activity {activity_id}", exc_info=True)
        best_efforts = []

    detail = {
        'duration_elapsed_sec':  summary.get('duration'),
        'duration_active_sec':   summary.get('movingDuration'),
        'elevation_gain_m':      summary.get('elevationGain'),
        'calories':              summary.get('calories'),
        'avg_speed_kph':         round((summary.get('averageSpeed') or 0) * 3.6, 1),
        'avg_power':             summary.get('averagePower'),
        'ftp':                   summary.get('functionalThresholdPower'),
        'training_effect':       round(summary.get('trainingEffect') or 0, 1),
        'anaerobic_te':          round(summary.get('anaerobicTrainingEffect') or 0, 1),
        'training_effect_label': summary.get('trainingEffectLabel'),
        'weather':               _extract_detail_weather(weather_raw),
        'hr_zones':              hr_zones,
        'hr_series':             hr_series,
        'power_series':          power_series,
        'pauses':                pauses,
        'laps':                  _extract_detail_laps(laps_raw),
        'gear':                  get_activity_gear(activity_id),
        # Pool-swim-specific — harmless None for every other sport.
        # averageStrokes is strokes per length; averageSwimCadence is a
        # stroke *rate* (spm) — a different metric, not what "strokes per
        # length" on the activity-detail page means.
        'avg_swolf':               summary.get('averageSWOLF'),
        'avg_strokes_per_length':  round(summary.get('averageStrokes') or 0, 1) or None,
        # Fastest 5K / 20-min power / 100 m … inside this activity, keyed by
        # personal-record type — db.upsert_activity_detail indexes them for
        # the Fitness page's close calls.
        'best_efforts':            best_efforts,
    }

    if _is_multisport(activity_raw):
        athlete = get_athlete_profile()
        sub_activities = _fetch_sub_activities(
            _child_activity_ids(activity_raw), weight_kg=athlete['weight_kg'])
        detail['sub_activities'] = sub_activities
        detail['gear'] = _merge_gear(detail['gear'], sub_activities)

    route = _extract_route(details_raw)
    return detail, route


# ── PUBLIC TOOL FUNCTIONS ─────────────────────────────────────────────────────

def get_activity(activity_id: int) -> dict:
    """
    Get full detail for a single activity including lap splits, structured-
    workout interval/phase breakdown (warmup/active/recovery/rest/cooldown,
    for activities with a targeted workout), HR zones, and weather conditions
    at the time of the activity.

    For a multisport activity (triathlon, duathlon, …) the result also carries
    a 'sub_activities' list with per-leg detail — swim, T1, bike, T2, run —
    each with its own discipline metrics and laps.

    The 'gear' list holds any shoes/bike linked to the activity, with the
    cumulative distance logged on each item. Multisport gear is attached to
    the individual legs, so each leg carries its own 'gear' and the top-level
    list is the union across them.

    Args:
        activity_id: Garmin activity ID
    """
    client = get_client()
    athlete = get_athlete_profile()

    activity_raw = client.get_activity(activity_id)
    laps_raw     = client.get_activity_splits(activity_id)
    hr_zones_raw = client.get_activity_hr_in_timezones(activity_id)

    try:
        weather_raw = client.get_activity_weather(activity_id)
    except Exception:
        weather_raw = None

    try:
        typed_splits_raw = client.get_activity_typed_splits(activity_id)
    except Exception:
        typed_splits_raw = None

    try:
        split_summaries_raw = client.get_activity_split_summaries(activity_id)
    except Exception:
        split_summaries_raw = None

    gear             = get_activity_gear(activity_id)

    summary          = _extract_activity_summary(activity_raw)
    laps             = _extract_laps(laps_raw, weight_kg=athlete['weight_kg'], sport=summary['type'])
    hr_zones         = _extract_hr_zones(hr_zones_raw, summary['duration_min'] * 60)
    weather          = _extract_weather(weather_raw)
    intervals        = _extract_intervals(typed_splits_raw, weight_kg=athlete['weight_kg'])
    interval_summary = _extract_interval_summary(split_summaries_raw)

    result = {
        'summary':          summary,
        'laps':             laps,
        'intervals':        intervals,
        'interval_summary': interval_summary,
        'hr_zones':         hr_zones,
        'weather':          weather,
        'gear':             gear,
    }

    if summary.get('type') == 'strength_training':
        from tools.strength_sets import activity_exercises_summary
        result['exercises'] = activity_exercises_summary(activity_id, client)

    if _is_multisport(activity_raw):
        result['sub_activities'] = _fetch_sub_activities(
            _child_activity_ids(activity_raw), weight_kg=athlete['weight_kg'])
        result['gear'] = _merge_gear(gear, result['sub_activities'])

    return result

def _activity_summary_from_list(a: dict) -> dict:
    """Extract compact summary fields from a Garmin activities-list entry."""
    out = {
        'id':            a.get('activityId'),
        'name':          a.get('activityName'),
        'type':          a.get('activityType', {}).get('typeKey', ''),
        'date':          a.get('startTimeLocal'),
        'distance_km':   round((a.get('distance') or 0) / 1000, 2),
        'duration_min':  round((a.get('duration') or 0) / 60, 1),
        'avg_hr':        a.get('averageHR'),
        'training_load': round(a.get('activityTrainingLoad') or 0, 1),
    }
    # Best 20-minute power, on rides with a power meter — what an FTP field
    # test is scored from (the dashboard's "Update FTP from test").
    if a.get('max20MinPower'):
        out['max_20min_power'] = round(a['max20MinPower'])
    # What the Activity tab shows per row and groups by: the key metric per
    # sport (power, pace, HR), Garmin's primary training benefit, and the
    # start/end points commute detection compares. Absent fields stay out
    # rather than being stored as None/0.
    extra = {
        'avg_speed_kph':         round(a['averageSpeed'] * 3.6, 2) if a.get('averageSpeed') else None,
        'avg_power':             _round_or_none(a.get('avgPower')),
        'normalized_power':      _round_or_none(a.get('normPower')),
        'max_hr':                a.get('maxHR'),
        'elevation_gain_m':      _round_or_none(a.get('elevationGain')),
        'moving_duration_min':   round(a['movingDuration'] / 60, 1) if a.get('movingDuration') else None,
        'pool_length_m':         _pool_length_m(a),
        'active_lengths':        a.get('activeLengths'),
        'training_effect_label': a.get('trainingEffectLabel'),
        'aerobic_te':            _round_or_none(a.get('aerobicTrainingEffect'), 1),
        'anaerobic_te':          _round_or_none(a.get('anaerobicTrainingEffect'), 1),
        'event_type':            (a.get('eventType') or {}).get('typeKey'),
        'start_lat':             a.get('startLatitude'),
        'start_lon':             a.get('startLongitude'),
        'end_lat':               a.get('endLatitude'),
        'end_lon':               a.get('endLongitude'),
    }
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _round_or_none(value, digits: int = 0):
    if value is None:
        return None
    return round(value) if digits == 0 else round(value, digits)


def _pool_length_m(a: dict) -> float | None:
    """Pool length in metres. The activities list reports it in the unit's
    base (centimetres, with unitOfPoolLength.factor 100) — divide it out."""
    length = a.get('poolLength')
    if not length:
        return None
    factor = (a.get('unitOfPoolLength') or {}).get('factor') or (100 if length > 100 else 1)
    return round(length / factor, 2)


def get_activities(
    limit: int = 10,
    sport_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[dict]:
    """
    Get a list of activities with summary metrics.
    When start_date is supplied the date-range endpoint is used (returns all
    matching activities regardless of limit).  When omitted the most-recent
    endpoint is used with the given limit.
    Args:
        limit:      Number of activities when no date range is given (default 10, max 50)
        sport_type: Optional filter — 'running', 'road_biking', 'lap_swimming', etc.
        start_date: Optional start date YYYY-MM-DD (inclusive)
        end_date:   Optional end date YYYY-MM-DD (inclusive, defaults to today)
    """
    client = get_client()
    if start_date:
        activities = client.get_activities_by_date(
            startdate=start_date,
            enddate=end_date,
            activitytype=sport_type,
        )
    else:
        limit = min(limit, 50)
        activities = client.get_activities(0, limit, activitytype=sport_type) \
            if sport_type else client.get_activities(0, limit)
    return [_activity_summary_from_list(a) for a in activities]

def _aggregate_activities(activities: list[dict]) -> dict:
    """Aggregate a list of raw Garmin activities-list entries into totals and
    averages. Missing numeric fields are treated as 0."""
    count = len(activities)
    total_distance_m = sum((a.get('distance') or 0) for a in activities)
    total_duration_s = sum((a.get('duration') or 0) for a in activities)
    total_calories = sum((a.get('calories') or 0) for a in activities)
    total_elevation_m = sum((a.get('elevationGain') or 0) for a in activities)

    total_distance_km = round(total_distance_m / 1000, 2)
    total_duration_min = round(total_duration_s / 60, 1)

    return {
        'count':              count,
        'total_distance_km':  total_distance_km,
        'total_duration_min': total_duration_min,
        'total_calories':     round(total_calories),
        'total_elevation_m':  round(total_elevation_m),
        'avg_distance_km':    round(total_distance_km / count, 2) if count else 0,
        'avg_duration_min':   round(total_duration_min / count, 1) if count else 0,
    }


def get_activity_summary(
    start_date: str,
    end_date: str,
    sport_type: str | None = None,
) -> dict:
    """
    Get aggregated training stats for activities in a date range.
    When sport_type is given, returns totals/averages for that sport. When
    omitted, returns overall totals plus a per-sport breakdown under 'by_sport'.
    Args:
        start_date: Start date YYYY-MM-DD (inclusive)
        end_date:   End date YYYY-MM-DD (inclusive)
        sport_type: Optional filter — 'running', 'road_biking', 'lap_swimming', etc.
    """
    client = get_client()
    activities = client.get_activities_by_date(
        startdate=start_date,
        enddate=end_date,
        activitytype=sport_type,
    )

    result = {
        'period':     f"{start_date} to {end_date}",
        'sport_type': sport_type,
    }
    result.update(_aggregate_activities(activities))

    if sport_type is None:
        by_sport: dict[str, list[dict]] = {}
        for a in activities:
            t = a.get('activityType', {}).get('typeKey', 'unknown')
            by_sport.setdefault(t, []).append(a)
        result['by_sport'] = {
            t: _aggregate_activities(acts) for t, acts in by_sport.items()
        }

    return result


def week_bounds(week_offset: int = 0) -> tuple[date, date]:
    """The Monday and Sunday (today, if that's sooner) of the given week.

    ``week_offset``: 0 = current week, 1 = last week, 2 = two weeks ago, …
    """
    today = local_today()
    week_monday = today - timedelta(days=today.weekday() + week_offset * 7)
    week_sunday = week_monday + timedelta(days=6)
    # Don't ask for future dates
    if week_sunday > today:
        week_sunday = today
    return week_monday, week_sunday


def _aggregate_weekly_summary(week_monday: date, week_sunday: date, summaries: list[dict],
                               sport_type: str | None = None) -> dict:
    """Shared shape for get_weekly_summary's result, whether ``summaries``
    came from a live Garmin call or from the activities table in Postgres."""
    total_distance_km = round(sum(a['distance_km'] for a in summaries), 2)
    total_duration_min = round(sum(a['duration_min'] for a in summaries), 1)
    total_training_load = round(sum(a['training_load'] for a in summaries), 1)
    # Breakdown by type
    by_type: dict[str, dict] = {}
    for a in summaries:
        t = a['type']
        if t not in by_type:
            by_type[t] = {'count': 0, 'distance_km': 0.0, 'duration_min': 0.0}
        by_type[t]['count'] += 1
        by_type[t]['distance_km'] = round(by_type[t]['distance_km'] + a['distance_km'], 2)
        by_type[t]['duration_min'] = round(by_type[t]['duration_min'] + a['duration_min'], 1)
    return {
        'week_start': week_monday.isoformat(),
        'week_end':   week_sunday.isoformat(),
        'sport_type_filter': sport_type,
        'total_activities':  len(summaries),
        'total_distance_km': total_distance_km,
        'total_duration_min': total_duration_min,
        'total_training_load': total_training_load,
        'by_type': by_type,
        'activities': summaries,
    }


def get_weekly_summary(week_offset: int = 0, sport_type: str | None = None) -> dict:
    """
    Get an aggregated summary of activities for a Monday-to-Sunday week.
    Args:
        week_offset: 0 = current week, 1 = last week, 2 = two weeks ago, …
        sport_type:  Optional filter — 'running', 'road_biking', 'lap_swimming', etc.
    """
    week_monday, week_sunday = week_bounds(week_offset)
    client = get_client()
    activities = client.get_activities_by_date(
        startdate=week_monday.isoformat(),
        enddate=week_sunday.isoformat(),
        activitytype=sport_type,
    )
    summaries = [_activity_summary_from_list(a) for a in activities]
    return _aggregate_weekly_summary(week_monday, week_sunday, summaries, sport_type)


def get_weekly_summary_from_db(week_offset: int = 0) -> dict:
    """Same shape as get_weekly_summary(), computed entirely from the
    ``activities`` table in Postgres — no live Garmin call.

    Used by the dashboard's DB-backed path (tools/dashboard.py) so browsing
    old weeks on the Activity tab, and the Today tab's own current-week
    widget, never touch Garmin's API directly (issue 85). Only sees weeks
    that sync_garmin.py has actually synced — an un-synced week reads back
    as zero activities rather than raising, same as a real quiet week.
    """
    import db

    week_monday, week_sunday = week_bounds(week_offset)
    rows = db.get_weekly_activities(week_monday.isoformat(), (week_sunday + timedelta(days=1)).isoformat())
    summaries = [r["summary"] for r in rows if r.get("summary")]
    return _aggregate_weekly_summary(week_monday, week_sunday, summaries)


def _swim_set_from_lap(lap: dict, activity: dict) -> dict | None:
    """Build a continuous-swim-set record from one swim lapDTO.

    Each lapDTO in a pool swim is one continuous set (rest laps have zero
    distance and are skipped). The distance field is already in meters.
    Returns None for non-swimming (zero-distance) laps.
    """
    distance = lap.get('distance') or 0
    if distance <= 0:
        return None

    duration = lap.get('duration') or 0
    swolf = lap.get('averageSWOLF')

    return {
        'distance_m':    round(distance, 1),
        'duration_s':    round(duration, 1),
        'pace_per_100m': _fmt_pace_100m(distance, duration),
        'lengths':       lap.get('numberOfActiveLengths'),
        'avg_swolf':     round(swolf) if swolf is not None else None,
        'stroke':        lap.get('swimStroke'),
        'avg_hr':        lap.get('averageHR'),
        'activity_name': activity.get('activityName'),
        'date':          (activity.get('startTimeLocal') or '')[:10] or None,
        'activity_id':   activity.get('activityId'),
    }


def get_swim_records(months: int = 6, top_n: int = 5) -> dict:
    """
    Find the longest unbroken swim sets across recent swim activities.

    Continuous distance (a single unbroken set), not total session distance, is
    the key triathlon metric. Each swim lap is one continuous set; all sets from
    the scanned period are ranked by distance and the top N returned.

    Args:
        months: Look back this many months from today (default 6).
        top_n:  Number of longest sets to return (default 5).
    """
    client = get_client()
    today = local_today()
    start = _months_ago(today, months)

    swims = client.get_activities_by_date(
        startdate=start.isoformat(),
        enddate=today.isoformat(),
        activitytype='swimming',
    ) or []

    sets: list[dict] = []
    for swim in swims:
        activity_id = swim.get('activityId')
        if activity_id is None:
            continue
        try:
            splits = client.get_activity_splits(activity_id) or {}
        except Exception:
            continue
        for lap in splits.get('lapDTOs') or []:
            swim_set = _swim_set_from_lap(lap, swim)
            if swim_set is not None:
                sets.append(swim_set)

    sets.sort(key=lambda s: s['distance_m'], reverse=True)

    return {
        'period':        f"{start.isoformat()} to {today.isoformat()}",
        'swims_scanned': len(swims),
        'longest_sets':  sets[:top_n],
    }


def download_activity_fit(activity_id: int) -> dict:
    """Download the original FIT file for an activity, base64-encoded.

    Garmin serves the ORIGINAL format as a zip wrapping the .fit; it is
    unwrapped here so the result is the raw FIT file. Raises ValueError with a
    clear message for an unknown activity or a failed/empty download.
    """
    client = get_client()
    try:
        data = client.download_activity(
            activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
        )
    except Exception as e:
        msg = str(e)
        if "404" in msg or "not found" in msg.lower():
            raise ValueError(f"No activity found with id {activity_id}.") from e
        raise ValueError(
            f"Failed to download FIT file for activity {activity_id}: {msg}"
        ) from e
    if not data:
        raise ValueError(f"Garmin returned no FIT data for activity {activity_id}.")
    data = bytes(data)
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
                if not names:
                    raise ValueError(
                        f"Download for activity {activity_id} contained no .fit file."
                    )
                data = zf.read(names[0])
        except zipfile.BadZipFile as e:
            raise ValueError(
                f"Download for activity {activity_id} was a corrupt zip: {e}"
            ) from e
    return {
        "activity_id": activity_id,
        "filename": f"{activity_id}.fit",
        "size_bytes": len(data),
        "fit_base64": base64.b64encode(data).decode("ascii"),
    }


def _extract_upload_result(resp) -> dict:
    """Normalise a Garmin upload response (dict, JSON string, bytes, or
    Response-like) to a dict. Anything unparseable becomes {}."""
    if hasattr(resp, "json") and callable(resp.json):
        try:
            resp = resp.json()
        except Exception:  # noqa: BLE001
            resp = getattr(resp, "text", None) or {}
    if isinstance(resp, (bytes, bytearray)):
        resp = resp.decode("utf-8", "replace")
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            return {}
    if isinstance(resp, list):  # bare list of import results
        resp = {"successes": resp}
    return resp if isinstance(resp, dict) else {}


def _id_from_item(item):
    if isinstance(item, dict):
        for key in ("internalId", "activityId", "id"):
            if item.get(key) is not None:
                return item[key]
    elif isinstance(item, int) and not isinstance(item, bool):
        return item
    return None


def _parse_upload_activity_id(status: dict):
    """Find the new activity id in any known upload response shape."""
    for result in (status.get("detailedImportResult"), status):
        if not isinstance(result, dict):
            continue
        successes = result.get("successes") or []
        if isinstance(successes, dict):
            successes = [successes]
        for item in successes:
            found = _id_from_item(item)
            if found is not None:
                return found
        if not (result.get("failures") or []):
            found = _id_from_item(result)
            if found is not None:
                return found
    return None


def _recent_activity_list(client, limit: int = 5) -> list[dict]:
    """Newest-first activity list; [] on any error or odd shape."""
    try:
        acts = client.get_activities(0, limit)
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(acts, list):
        return []
    return [a for a in acts if isinstance(a, dict) and a.get("activityId") is not None]


def _looks_just_created(a: dict, now: datetime, window_s: int = 600) -> bool:
    """True if an activity-list entry carries a creation/upload timestamp within
    the last few minutes."""
    for key in ("uploadDate", "createdDate", "createDate", "uploadedDate"):
        val = a.get(key)
        if not val:
            continue
        try:
            if isinstance(val, (int, float)):
                ts = datetime.fromtimestamp(val / 1000, tz=timezone.utc)
            else:
                ts = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        if abs((now - ts).total_seconds()) <= window_s:
            return True
    return False


# Fallback lookup: 5 checks, 10s apart (~40s total) to outlast list lag.
_UPLOAD_LOOKUP_ATTEMPTS = 5
_UPLOAD_LOOKUP_DELAY_S = 10


def upload_activity_fit(fit_base64: str, filename: str = "activity.fit") -> dict:
    """Upload a FIT file (base64-encoded) to Garmin Connect as a NEW activity.

    Uploading never amends an existing activity. Returns activity_id (parsed
    from the import result, or, if Garmin's response carries no id, found by
    looking up the newly created activity), filename, size_bytes and the raw
    upload_status. Raises ValueError for bad base64, empty data, an upload
    Garmin rejects (including duplicates) or any upload failure.
    """
    if not fit_base64 or not str(fit_base64).strip():
        raise ValueError("fit_base64 is empty; provide the base64-encoded FIT file.")
    try:
        data = base64.b64decode(fit_base64, validate=True)
    except Exception as e:  # binascii.Error / ValueError
        raise ValueError(f"fit_base64 is not valid base64: {e}") from e
    if not data:
        raise ValueError("Decoded FIT data is empty.")

    # Only the basename is used, and the extension must be one the library
    # accepts; default to .fit so a odd filename can't escape the temp dir.
    name = os.path.basename(filename or "") or "activity.fit"
    if not name.lower().endswith(".fit"):
        name = f"{name}.fit"

    client = get_client()
    # Snapshot of existing ids so the fallback can tell which activity is new.
    before_ids = {a["activityId"] for a in _recent_activity_list(client)}
    with tempfile.TemporaryDirectory(prefix="garmin_fit_") as tmp:
        path = os.path.join(tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        try:
            resp = client.upload_activity(path)
        except Exception as e:
            msg = str(e)
            if "409" in msg or "duplicate" in msg.lower():
                raise ValueError(
                    f"Garmin rejected the upload as a duplicate activity: {msg}"
                ) from e
            raise ValueError(f"Failed to upload FIT file: {msg}") from e

    status = _extract_upload_result(resp)
    result = status.get("detailedImportResult", status)
    failures = (result.get("failures") if isinstance(result, dict) else None) or []
    activity_id = _parse_upload_activity_id(status)

    if activity_id is None and not failures:
        # Garmin created the activity but the response had no usable id. Its
        # activity list lags the upload response by seconds to a minute, so
        # poll a few times before giving up.
        for attempt in range(_UPLOAD_LOOKUP_ATTEMPTS):
            if attempt:
                time.sleep(_UPLOAD_LOOKUP_DELAY_S)
            recent = _recent_activity_list(client)
            now = datetime.now(timezone.utc)
            new = [a for a in recent if a["activityId"] not in before_ids]
            if before_ids and new:
                activity_id = new[0]["activityId"]
            elif not before_ids and recent and _looks_just_created(recent[0], now):
                activity_id = recent[0]["activityId"]
            if activity_id is not None:
                break

    if activity_id is None:
        detail = f" Garmin reported: {failures}" if failures else ""
        raise ValueError(
            f"Upload did not create an activity.{detail} Raw response: {resp!r}"
        )
    return {
        "activity_id": activity_id,
        "filename": name,
        "size_bytes": len(data),
        "upload_status": status,
    }


def delete_activity(activity_id: int) -> dict:
    """Permanently delete an activity from Garmin Connect.

    Raises ValueError for an unknown activity or a failed delete.
    """
    client = get_client()
    try:
        client.delete_activity(str(activity_id))
    except Exception as e:
        msg = str(e)
        if "404" in msg or "not found" in msg.lower():
            raise ValueError(f"No activity found with id {activity_id}.") from e
        raise ValueError(f"Failed to delete activity {activity_id}: {msg}") from e
    return {"activity_id": activity_id, "deleted": True}


def rename_activity(activity_id: int, name: str) -> dict:
    """Rename an activity on Garmin Connect.

    Raises ValueError for a blank name, an unknown activity or a failed rename.
    """
    if not name or not name.strip():
        raise ValueError("name is empty; provide the new activity name.")
    client = get_client()
    try:
        client.set_activity_name(str(activity_id), name)
    except Exception as e:
        msg = str(e)
        if "404" in msg or "not found" in msg.lower():
            raise ValueError(f"No activity found with id {activity_id}.") from e
        raise ValueError(f"Failed to rename activity {activity_id}: {msg}") from e
    return {"activity_id": activity_id, "name": name, "renamed": True}


def set_activity_type(activity_id: int, type_key: str) -> dict:
    """Change an activity's type on Garmin Connect (e.g. "bouldering").

    Raises ValueError for a blank or unknown type key, an unknown activity or
    a failed update.
    """
    if not type_key or not type_key.strip():
        raise ValueError("type_key is empty; provide the new activity type key.")
    client = get_client()
    try:
        types = client.get_activity_types() or []
        match = next((t for t in types if t.get("typeKey") == type_key), None)
        if match is None:
            wanted = type_key.strip().lower()
            match = next(
                (t for t in types if str(t.get("typeKey", "")).lower() == wanted),
                None,
            )
        if match is None:
            raise LookupError(f"Unknown activity type key {type_key!r}.")
        client.set_activity_type(
            str(activity_id),
            match["typeId"],
            match["typeKey"],
            match.get("parentTypeId"),
        )
        activity = client.get_activity(str(activity_id))
    except LookupError as e:
        raise ValueError(str(e)) from e
    except Exception as e:
        msg = str(e)
        if "404" in msg or "not found" in msg.lower():
            raise ValueError(f"No activity found with id {activity_id}.") from e
        raise ValueError(
            f"Failed to set activity type for activity {activity_id}: {msg}"
        ) from e
    result = (activity or {}).get("activityType") or {}
    return {
        "activity_id": activity_id,
        "type_key": result.get("typeKey"),
        "type_id": result.get("typeId"),
        "parent_type_id": result.get("parentTypeId"),
        "updated": True,
    }
