export type AppointmentTypeId =
  | "new-patient"
  | "follow-up"
  | "annual-physical"
  | "lab-work";

export type PendingActionType =
  | "book"
  | "reschedule"
  | "cancel"
  | "confirm"
  | "replace";

export type ChatActionEventType = "confirm" | "decline";

export interface AppointmentSlot {
  slot_id: string;
  type_id: AppointmentTypeId;
  starts_at: string;
  ends_at: string;
  duration_minutes: number;
  display_label: string;
}

export interface DayAvailabilitySummary {
  date: string;
  open_slots: number;
  first_start?: string | null;
  last_start?: string | null;
}

export interface SlotsSsePayload {
  type_id?: string | null;
  time_zone?: string | null;
  days: DayAvailabilitySummary[];
  slots: AppointmentSlot[];
  next_cursor?: string | null;
}

export interface PendingActionSummary {
  pending_action_id: string;
  action_type: PendingActionType;
  readback: string;
  expires_at: string;
  advisory_note?: string | null;
}

export interface HandoffSsePayload {
  clinic_phone: string;
  office_hours_summary: string;
  callback_available: boolean;
}

export interface ActionOutcomePayload {
  status: "succeeded" | "failed" | "declined" | "unknown";
  action_type?: PendingActionType;
  confirmation_code?: string;
  appointment_id?: string;
  code?: string;
}

export interface DoneSsePayload {
  degraded: boolean;
  pending_active?: boolean;
  banner?: string;
  outcome?: ActionOutcomePayload;
}

export interface ErrorSsePayload {
  code: string;
  message: string;
}

export interface TokenSsePayload {
  text: string;
}

export interface ChatSessionResponse {
  session_active: boolean;
  idle_timeout_seconds: number;
}

export interface ChatHistoryItem {
  role: "user" | "assistant";
  text: string;
  timestamp: string;
}

export interface ChatHistoryResponse {
  messages: ChatHistoryItem[];
  pending_action: PendingActionSummary | null;
}

export interface ProblemDetail {
  type?: string;
  title?: string;
  status?: number;
  detail?: string;
  instance?: string;
  code?: string;
  trace_id?: string;
}

export type SseEvent =
  | { event: "token"; data: TokenSsePayload }
  | { event: "slots"; data: SlotsSsePayload }
  | { event: "pending_action"; data: PendingActionSummary }
  | { event: "handoff"; data: HandoffSsePayload }
  | { event: "done"; data: DoneSsePayload }
  | { event: "error"; data: ErrorSsePayload };

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  timestamp: string;
  slots?: AppointmentSlot[];
  /** IANA time zone the slot pills are displayed in (from the `slots` event). */
  slotsTimeZone?: string;
  /** True when the `slots` event carried a `next_cursor`, so "More times" can be offered. */
  hasMoreSlots?: boolean;
  selectedSlotId?: string;
  handoff?: HandoffSsePayload;
  outcome?: ActionOutcomePayload;
  /** Present on captions and outcomes from a voice call so they are marked "Voice". */
  source?: "voice";
  /** Present on call-ended divider notices placed in the chat log. */
  kind?: "voice-notice";
}
