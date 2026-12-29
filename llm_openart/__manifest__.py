{
    "name": "LLM - OpenArt Provider",
    "summary": "OpenArt's image and video models (Seedance, Kling, Veo…) through its MCP server",
    "description": """
        OpenArt as an llm.provider: its models become llm.model records that odoo_generate
        calls like any other. Talks to OpenArt's MCP server (llm_mcp_client, OAuth sign-in).
        Photos, voices and clips given as Odoo attachments are uploaded to OpenArt first.
        Generations are queued at OpenArt and their results replayed when ready (llm_generate).
    """,
    "author": "Apexive Solutions LLC",
    "website": "https://github.com/apexive/odoo-llm",
    "category": "Technical",
    "version": "18.0.1.0.0",
    "depends": ["llm_generate", "llm_mcp_client"],
    "data": ["views/llm_provider_views.xml"],
    "license": "LGPL-3",
    "installable": True,
}
