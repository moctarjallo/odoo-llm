def migrate(cr, version):
    """Models fetched before every Claude model counted as multimodal kept "chat"."""
    cr.execute(
        """
        UPDATE llm_model m SET model_use = 'multimodal'
          FROM llm_provider p
         WHERE m.provider_id = p.id AND p.service = 'anthropic' AND m.model_use = 'chat'
        """
    )
