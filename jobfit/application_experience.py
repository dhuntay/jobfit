"""Calculate conservative tenure from verified dates without treating part-time work as FTE."""
from datetime import date


def experience_summary(verified, *, as_of=None):
    timeline = verified.get("experience_timeline")
    if not timeline:
        return None
    as_of = as_of or date.today()
    start_year = timeline["it_start_year"]
    # Only the year is known. Use its last possible day for the elapsed lower bound.
    lower_bound = date(start_year, 12, 31)
    years = max(0, as_of.year - lower_bound.year - ((as_of.month, as_of.day) < (12, 31)))
    role = timeline["blue_cross_blue_shield"]
    start_y, start_m = map(int, role["start_month"].split("-"))
    end_y, end_m = map(int, role["end_month"].split("-"))
    return {"minimum_calendar_years_since_it_start": years,
            "overall_it_experience_claim": timeline["overall_it_experience_claim"],
            "blue_cross_calendar_months_inclusive": (end_y-start_y)*12 + end_m-start_m + 1,
            "is_full_time_equivalent": False}
