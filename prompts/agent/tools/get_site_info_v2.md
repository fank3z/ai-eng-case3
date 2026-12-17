---
version: v2
---
[MCP noc-data] Site passport from the network inventory: region, vendor, technologies, category (regular / aggregation / critical_infra). Read-only.
Use for: questions about a specific site SITE-#### («який вендор на SITE-0412»). Not for general rules (search_docs); if no site code is given — ask the user first.
Arg: site_code SITE-#### (4 digits, pad with zeros: «сайт 412» → SITE-0412). forbidden (403) = the site belongs to another region — do not try to get the data another way.
