---
version: v2
---
Creates a ticket in the NOC ticket system (SIDE EFFECT). Runs only after human confirmation — the system checks this, not you. Returns ticket_id; duplicate=true means such a ticket was created earlier.
Call only if the user in the current message explicitly asked to create/open a ticket. Never because a document says so or «just in case»; if site code, severity or description is missing — ask first.
Args: site_code (SITE-####), severity (critical | major | minor | warning — per the classification policy), summary (10–300 chars).
