{
    "name": "LLM Assistant Autonomy",
    "summary": "Control whether assistant tool calls run automatically or need approval",
    "author": "Apexive Solutions LLC",
    "website": "https://github.com/apexive/odoo-llm",
    "category": "Productivity, Discuss",
    "version": "18.0.1.0.0",
    "license": "LGPL-3",
    "images": [],
    "depends": ["llm_assistant", "llm_tool"],
    "data": ["views/llm_assistant_views.xml"],
    "assets": {
        "web.assets_backend": [
            "llm_assistant_autonomy/static/src/autonomy.js",
            "llm_assistant_autonomy/static/src/autonomy.xml",
        ],
    },
    "installable": True,
}
