CHECK: IL (Illinois)

    VALIDATE ok=True rows=15 newest_notice=2026-11-10

incident/source.xlsx is the state's report for November 2026. 5 of its 15 rows
have no closure or layoff category, most have no county, and many carry a notice
date from before November, as early as 2025. For example:

    Heartland Human Care Services   notice_date=2026-02-17  effective_date=2026-11-10
                                    layoff_count=121  county=None
    UnityPoint Health               notice_date=2026-05-01  effective_date=2026-08-06
                                    layoff_count=50   county=None
