# Daily activity and claimed rewards

The normal daily task reads the bounded activity counter up to three times. A valid zero and an unreadable counter have different meanings. The farming path uses values from 0 to 100; an unreadable value cannot certify completion.

For read-only reward inspection, two consecutive identical values above 100 also permit checking the five reward markers on the current frame. Every marker must match the shipped template in its own slot at the configured confidence. Ready chests and incomplete animations remain unconfirmed.

Run `TestDailyRewardStatusInspection.py` and `test_daily_activity_read.py` after changing the recognizer. Replay captured frames from before and after claiming with the same model and template.
