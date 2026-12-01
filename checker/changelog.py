"""Release notes shown on the dashboard's Changelog page, newest first.

Add a new dict at the top for each release and bump __version__ in checker/__init__.py.
Each change has a heading, a one or two line description, and an optional anchor on the
Docs page (/docs#<anchor>) for readers who want the details.
"""

CHANGELOG = [
    {
        "version": "1.1.0",
        "date": "2026-12-01",
        "changes": [
            {
                "heading": "Enrichment indexing status checks",
                "description": "Viper Keeper now monitors attribute enrichment sites alongside Shopify and "
                               "BigCommerce, with their own alert recipients and their own check schedule.",
                "docs": "alerts",
            },
            {
                "heading": "Slack command",
                "description": "Type /viper-check status <site key> in any Slack channel or DM to get a site's "
                               "latest full or delta status, or /viper-check to run a check on demand.",
                "docs": "slack",
            },
            {
                "heading": "Onboard site keys from the dashboard",
                "description": "Add a new site key with Add site on the Overview page, no CSV edit or redeploy "
                               "needed. It is included from the next check.",
                "docs": "sites",
            },
        ],
    },
]
