import { RiverbendChatWidget } from "./riverbend-chat-widget.js";

export { RiverbendChatWidget } from "./riverbend-chat-widget.js";
export { ChatApiClient, ChatApiError, parseSseStream } from "./sse-client.js";
export type * from "./types.js";

if (typeof customElements !== "undefined" && !customElements.get("riverbend-chat-widget")) {
  customElements.define("riverbend-chat-widget", RiverbendChatWidget);
}

