
from datetime import datetime, timedelta
from typing import List, Dict

from flask import Flask, render_template, request

app = Flask(__name__)


# ---------- time helpers ---------- #

def parse_time(time_str: str) -> datetime:
    """Parse 'HH:MM' into a datetime today."""
    return datetime.strptime(time_str, "%H:%M")


def sleep_duration_hours(bed_str: str, wake_str: str) -> float:
    """
    Compute hours between bed and wake, assuming wake is NEXT day.
    Example: 23:00 -> 07:00 = 8h.
    """
    bed = parse_time(bed_str)
    wake = parse_time(wake_str)
    if wake <= bed:  # wake is next day
        wake = wake + timedelta(days=1)
    return (wake - bed).total_seconds() / 3600.0


def time_str_to_hours(s: str) -> float:
    """Convert 'HH:MM' to hours in [0, 24)."""
    t = parse_time(s)
    return t.hour + t.minute / 60.0


def hours_to_str(h: float) -> str:
    """Convert hours (can be >24, wraps) to 24h 'HH:MM'."""
    h = h % 24.0
    hh = int(h)
    mm = int(round((h - hh) * 60))
    if mm == 60:
        mm = 0
        hh = (hh + 1) % 24
    return f"{hh:02d}:{mm:02d}"


def diff_clock(start: float, end: float) -> float:
    """Positive hours going from start -> end on a 24h clock."""
    return (end - start) % 24.0


def is_between_clock(t: float, start: float, end: float) -> bool:
    """
    True if t is in [start, end) on a circular 24h clock.
    Handles wrap-around (e.g. 23:00 to 07:00).
    """
    if start <= end:
        return start <= t < end
    else:
        return t >= start or t < end


# ---------- circadian windows ---------- #

def compute_windows(bed_str: str, wake_str: str) -> Dict[str, Dict[str, str]]:
    """
    Compute dynamic circadian windows from bed & wake times.

    We treat bed as "tonight" and wake as "tomorrow morning" (next-day).
    Returns a dict of windows, each as {"start": "HH:MM", "end": "HH:MM"}.
    """
    bed_h = time_str_to_hours(bed_str)
    wake_h = time_str_to_hours(wake_str)

    awake_duration = diff_clock(wake_h, bed_h)
    if awake_duration < 10.0:  # safety for odd schedules
        awake_duration = 10.0

    # Light windows
    natural_start = wake_h
    natural_end = wake_h + 2.0  # first ~2h after wake

    evening_start = bed_h - 4.0  # ~4h before bed
    dim_start = bed_h - 2.0      # ~2h before bed

    neutral_start = natural_end
    neutral_end = evening_start
    if diff_clock(neutral_start, neutral_end) < 1.0:
        neutral_end = neutral_start + 2.0  # fallback

    wind_start = evening_start
    wind_end = dim_start
    if diff_clock(wind_start, wind_end) < 1.0:
        wind_end = wind_start + 1.5

    dim_end = bed_h

    sleep_start = bed_h
    sleep_end = wake_h  # next day

    # Caffeine windows
    avoid_early_start = wake_h
    avoid_early_end = wake_h + 1.5  # first ~90min after wake

    caffeine_start = avoid_early_end
    caffeine_end = bed_h - 6.0      # stop ~6h before bed
    if diff_clock(caffeine_start, caffeine_end) < 2.0:
        caffeine_end = caffeine_start + 2.0  # fallback

    avoid_late_start = caffeine_end
    avoid_late_end = bed_h

    def interval(start_h: float, end_h: float) -> Dict[str, str]:
        return {"start": hours_to_str(start_h), "end": hours_to_str(end_h)}

    return {
        "avoid_early": interval(avoid_early_start, avoid_early_end),
        "caffeine_window": interval(caffeine_start, caffeine_end),
        "avoid_late": interval(avoid_late_start, avoid_late_end),
        "natural_light": interval(natural_start, natural_end),
        "neutral_light": interval(neutral_start, neutral_end),
        "evening_wind": interval(wind_start, wind_end),
        "dim_light": interval(dim_start, dim_end),
        "sleep": interval(sleep_start, sleep_end),
    }


# ---------- energy curve ---------- #

def build_energy_curve(
    bed_str: str,
    wake_str: str,
    body_battery: int,
    crash_pattern: str,
) -> List[float]:
    """
    Build a smoother 24h energy curve that depends on bed & wake times.

    - Very low during sleep.
    - Ramps up after wake.
    - Midday plateau.
    - Gradual decline into evening / pre-bed.
    - crash_pattern adds an extra dip either early or late in the day.

    Returns a list of values in [0, 1] at 15-minute resolution (96 points).
    """
    bed_h = time_str_to_hours(bed_str)
    wake_h = time_str_to_hours(wake_str)
    awake_duration = diff_clock(wake_h, bed_h)
    if awake_duration < 10.0:
        awake_duration = 10.0

    scale = body_battery / 100.0
    num_points = 96  # 15 min
    fine: List[float] = []

    for i in range(num_points):
        t = i * (24.0 / num_points)  # hour of day [0,24)

        if is_between_clock(t, bed_h, wake_h):
            # sleeping
            base = 0.12
        else:
            tau = diff_clock(wake_h, t)  # hours since wake
            if tau > awake_duration:
                base = 0.25  # late night/pre-wake
            else:
                early_ramp = 1.5
                mid_peak = awake_duration * 0.4
                late_start = awake_duration * 0.75

                if tau < early_ramp:
                    base = 0.35 + 0.4 * (tau / early_ramp)       # 0.35→0.75
                elif tau < mid_peak:
                    base = 0.75 + 0.12 * ((tau - early_ramp) /
                                          max(mid_peak - early_ramp, 1e-6))
                elif tau < late_start:
                    base = 0.87 - 0.15 * ((tau - mid_peak) /
                                          max(late_start - mid_peak, 1e-6))
                else:
                    base = 0.72 - 0.32 * ((tau - late_start) /
                                          max(awake_duration - late_start, 1e-6))

                # crash pattern dips
                if crash_pattern == "early_crash" and 3.0 <= tau <= 8.0:
                    base -= 0.15
                elif crash_pattern == "late_crash" and tau >= 8.0:
                    base -= 0.15

        val = max(0.0, min(1.0, base * scale))
        fine.append(val)

    # 3-point moving average smoothing
    smooth: List[float] = []
    for i, v in enumerate(fine):
        prev = fine[i - 1] if i > 0 else v
        nxt = fine[i + 1] if i < len(fine) - 1 else v
        smooth.append((prev + v + nxt) / 3.0)

    return smooth


# ---------- scoring model ---------- #

def score_day(form_data: dict) -> dict:
    """
    Rule-based "today → tomorrow" model.
    """
    bed_time = form_data["bed_time"]
    wake_time = form_data["wake_time"]
    caffeine_level = form_data["caffeine_level"]
    caffeine_last = form_data["caffeine_last"]
    alcohol_level = form_data["alcohol_level"]
    alcohol_timing = form_data["alcohol_timing"]
    movement = form_data["movement"]
    stress = form_data["stress"]
    screens_in_bed = form_data["screens_in_bed"]

    battery = 90
    tags: List[str] = []
    messages: List[str] = []

    # --- sleep ---
    sleep_hours = sleep_duration_hours(bed_time, wake_time)
    if sleep_hours < 6:
        battery -= 20
        tags.append("Sleep duration ↓")
        messages.append("Short sleep window (<6h) limits overnight recharge.")
    elif sleep_hours < 7:
        battery -= 10
        tags.append("Sleep slightly short")
        messages.append("Sleep between 6–7h slightly reduces recovery.")
    else:
        messages.append("Your sleep window is long enough for good recovery.")

    # --- caffeine amount ---
    if caffeine_level == "high":
        battery -= 5
        messages.append("High caffeine intake can keep arousal high into the night.")
    elif caffeine_level == "none":
        messages.append("No caffeine today avoids stimulation close to bedtime.")

    # --- caffeine timing ---
    if caffeine_last == "two_to_five":
        battery -= 7
        messages.append("Late afternoon caffeine slightly delays melatonin onset.")
    elif caffeine_last == "after_5":
        battery -= 15
        tags.append("Sleep onset ↓")
        messages.append("Caffeine after 5 pm likely pushes sleep onset later.")

    # --- alcohol ---
    if alcohol_level == "high":
        battery -= 20
        tags.extend(["Deep sleep ↓", "HRV ↓"])
        messages.append("Heavy drinking strongly suppresses deep sleep and HRV.")
    elif alcohol_level == "moderate" and alcohol_timing == "late":
        battery -= 15
        tags.extend(["Deep sleep ↓", "HRV ↓"])
        messages.append("Late alcohol suppresses deep sleep and lowers HRV.")
    elif alcohol_level == "light" and alcohol_timing == "with_dinner":
        battery -= 5
        tags.append("Deep sleep slightly ↓")
        messages.append("Even light alcohol can fragment sleep, especially with other stressors.")
    elif alcohol_level == "none":
        messages.append("No alcohol removes a major source of deep sleep disruption.")

    # --- stress ---
    if stress == "high":
        battery -= 10
        tags.append("Stress high")
        messages.append("High stress raises sympathetic tone and slows recovery.")
    elif stress == "medium":
        battery -= 5
        messages.append("Moderate stress slightly slows overnight recovery.")
    else:
        messages.append("Low stress supports better HRV and recovery.")

    # --- movement ---
    if movement == "low":
        battery -= 5
        tags.append("Movement low")
        messages.append("Very low movement reduces sleep pressure and metabolic health.")
    elif movement == "high":
        messages.append("Good movement today supports deeper sleep (if not too late).")

    # --- screens in bed ---
    if screens_in_bed == "yes":
        battery -= 5
        if "Sleep onset ↓" not in tags:
            tags.append("Sleep onset ↓")
        messages.append("Screens in bed can delay melatonin and sleep onset.")

    # clamp
    battery = max(20, min(95, battery))

    # --- crash pattern ---
    if sleep_hours < 6 or (caffeine_last == "after_5" and stress == "high"):
        crash_pattern = "early_crash"
        crash_text = "You’re likely to crash in the early afternoon."
    elif movement == "high" and caffeine_level in ("moderate", "high"):
        crash_pattern = "late_crash"
        crash_text = "You might feel OK earlier but fade hard in the evening."
    else:
        crash_pattern = "stable"
        crash_text = "Energy should be relatively stable across the day."

    # circadian pieces
    energy_curve = build_energy_curve(bed_time, wake_time, battery, crash_pattern)
    windows = compute_windows(bed_time, wake_time)

    # dedupe tags
    seen = set()
    unique_tags: List[str] = []
    for t in tags:
        if t not in seen:
            seen.add(t)
            unique_tags.append(t)

    # body battery summary
    if battery >= 80:
        battery_text = "You’re set up for strong overnight recharge."
    elif battery >= 60:
        battery_text = "You’ll recharge somewhat, but not fully."
    else:
        battery_text = "You’re likely to wake up undercharged."

    return {
        "body_battery": battery,
        "battery_text": battery_text,
        "crash_pattern": crash_pattern,
        "crash_text": crash_text,
        "energy_curve": energy_curve,
        "windows": windows,
        "tags": unique_tags,
        "messages": messages,
        "sleep_hours": round(sleep_hours, 1),
    }


# ---------- routes ---------- #

@app.route("/", methods=["GET", "POST"])
def index():
    prediction = None

    if request.method == "POST":
        form_data = {
            "bed_time": request.form.get("bed_time", "23:00"),
            "wake_time": request.form.get("wake_time", "07:00"),
            "caffeine_level": request.form.get("caffeine_level", "moderate"),
            "caffeine_last": request.form.get("caffeine_last", "two_to_five"),
            "alcohol_level": request.form.get("alcohol_level", "none"),
            "alcohol_timing": request.form.get("alcohol_timing", "with_dinner"),
            "movement": request.form.get("movement", "moderate"),
            "stress": request.form.get("stress", "medium"),
            "screens_in_bed": request.form.get("screens_in_bed", "no"),
        }
        prediction = score_day(form_data)

    return render_template("index.html", prediction=prediction)


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5050)
