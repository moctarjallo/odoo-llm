/** @odoo-module **/

import { Thread } from "@mail/core/common/thread";
import { patch } from "@web/core/utils/patch";
import { useOnChange } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";

/**
 * Patch Thread component for LLM threads; normal mail threads are unchanged.
 */
patch(Thread.prototype, {
  setup() {
    super.setup();
    this.llmStore = useService("llm.store");
    // Odoo skips the message fetch in the chatter, which loads its own record's
    // messages; an LLM thread shown there must load itself.
    useOnChange(
      () => [this.props.thread],
      (thread) => {
        if (this.env.inChatter && thread?.model === "llm.thread") {
          thread.fetchNewMessages();
        }
      }
    );
  },

  get isLLMThread() {
    return this.props.thread?.model === "llm.thread";
  },

  get isStreaming() {
    return this.isLLMThread && this.llmStore.getStreamingStatus();
  },

  /**
   * Squash consecutive LLM messages only when they share a role, so user,
   * assistant and tool messages each get their own bubble.
   */
  isSquashed(msg, prevMsg) {
    if (this.isLLMThread && prevMsg && msg.llm_role && prevMsg.llm_role) {
      return msg.llm_role === prevMsg.llm_role;
    }
    return super.isSquashed(msg, prevMsg);
  },
});
