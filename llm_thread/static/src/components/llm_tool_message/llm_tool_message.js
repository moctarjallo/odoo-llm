/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { Component, proxy, t, useProps } from "@odoo/owl";

/**
 * Component to display LLM tool messages with expandable sections
 */
export class LLMToolMessage extends Component {
  static template = "llm_thread.LLMToolMessage";

  setup() {
    this.props = useProps({ message: t.object() });
    this.state = proxy({
      showArgs: false,
      showResult: false,
    });
  }

  /**
   * Get tool data from message body_json
   */
  get toolData() {
    return this.props.message.body_json || {};
  }

  /**
   * Get tool name
   */
  get toolName() {
    return this.toolData.tool_name || _t("Unknown Tool");
  }

  /**
   * Get tool call ID
   */
  get toolCallId() {
    return this.toolData.tool_call_id || "N/A";
  }

  /**
   * Get tool status
   */
  get status() {
    return this.toolData.status || "unknown";
  }

  /**
   * Check if tool execution was successful
   */
  get isSuccess() {
    return this.status === "completed";
  }

  /**
   * Check if tool execution failed
   */
  get isError() {
    return this.status === "error";
  }

  /**
   * Get tool arguments as formatted JSON
   */
  get argumentsFormatted() {
    const args = this.toolData.arguments || {};
    return JSON.stringify(args, null, 2);
  }

  /**
   * Get tool result as formatted JSON
   */
  get resultFormatted() {
    if (this.isError) {
      return this.toolData.error || _t("Unknown error");
    }
    const result = this.toolData.result;
    if (typeof result === "string") {
      return result;
    }
    return JSON.stringify(result, null, 2);
  }

  /**
   * Get status icon name and classes
   */
  get statusIcon() {
    if (this.isSuccess) {
      return { icon: "check_circle", class: "text-success" };
    } else if (this.isError) {
      return { icon: "error", class: "text-danger" };
    } else if (this.status === "executing") {
      return { icon: "progress_activity", class: "oi-spin text-info" };
    }
    return { icon: "schedule", class: "text-muted" };
  }

  /**
   * Toggle arguments visibility
   */
  toggleArgs() {
    this.state.showArgs = !this.state.showArgs;
  }

  /**
   * Toggle result visibility
   */
  toggleResult() {
    this.state.showResult = !this.state.showResult;
  }
}
