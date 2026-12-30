/** @odoo-module **/

import { LLMToolMessage } from "@llm_thread/components/llm_tool_message/llm_tool_message";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { useState } from "@odoo/owl";

patch(LLMToolMessage.prototype, {
  setup() {
    super.setup();
    this.orm = useService("orm");
    this.llmStore = useService("llm.store");
    this.mailStore = useService("mail.store");
    this.autonomy = useState({ busy: false });
  },

  async decideAutonomy(decision) {
    if (this.autonomy.busy) return;
    this.autonomy.busy = true;
    try {
      const outcome = await this.orm.call("mail.message", "autonomy_decide", [[this.props.message.id], decision]);
      this.mailStore.insert({ "mail.message": [outcome.message] }, { html: true });
      if (["approve", "decline"].includes(outcome.status) && !outcome.pending) {
        await this.llmStore.startLLMStreaming(this.props.message.res_id, null);
      }
    } finally {
      this.autonomy.busy = false;
    }
  },
});
