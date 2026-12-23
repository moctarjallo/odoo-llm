from odoo.http import request

from odoo.addons.mail.controllers.webclient import WebclientController


class LLMWebclientController(WebclientController):
    def store_init_messaging(self, store):
        super().store_init_messaging(store)
        if not request.env.user._is_internal():
            return
        llm_threads = request.env["llm.thread"].search(
            [("user_id", "=", request.env.user.id), ("active", "=", True)],
            order="write_date DESC",
        )
        if llm_threads:
            store.add(
                llm_threads,
                "_store_thread_fields",
                as_thread=True,
                fields_params={"request_list": []},
            )
