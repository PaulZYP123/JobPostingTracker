export interface SessionUser {
  id: string;
  email: string;
  name: string;
  isStaff: boolean;
}

export interface AuthSessionPayload {
  authenticated: boolean;
  user_id: string | null;
  email: string | null;
  is_staff?: boolean;
  auth_method?: string;
  csrf_token?: string;
  linked_existing_account?: boolean;
}

export interface AuthChallenge {
  csrfToken: string;
  nonce: string;
}

export interface LinkConfirmationChallenge {
  email: string;
  linkToken: string;
  csrfToken: string;
  detail: string;
}

export interface Company {
  id: string;
  name: string;
  url: string;
}

export interface CompanyRow {
  id: string;
  name: string;
  career_url: string;
  is_active: boolean;
}

export interface SubscriptionRow {
  id: string;
  user_id: string;
  company_id: string;
  company_name: string | null;
  career_url: string | null;
  target_jobs?: string[];
  target_locations?: string[];
  include_existing_jobs?: boolean;
  is_active: boolean;
  subscribed_at?: number;
  updated_at?: number;
}

export interface UserProfile {
  id: string;
  email: string;
  display_name: string | null;
  timezone: string;
  digest_hour: number;
  new_subscriber_policy: "only_new" | "include_existing";
  is_active: boolean;
  followed_company_ids: string[];
  target_titles: string[];
  target_employment_type: string[];
  locations: string[];
  notification_turned_on: boolean;
  last_notified_at: number | null;
}

export interface UserProfilePatch {
  display_name?: string | null;
  timezone?: string;
  digest_hour?: number;
  new_subscriber_policy?: "only_new" | "include_existing";
  target_titles?: string[];
  target_employment_type?: string[];
  locations?: string[];
  notification_turned_on?: boolean;
}

export type DiscoveryStage =
  | "Queued"
  | "Processing"
  | "Awaiting confirmation"
  | "Completed";

export interface DiscoveryTask {
  id: string;
  name: string;
  url?: string;
}

export interface DiscoveryReview {
  name: string;
  url: string;
  location?: string;
  existingId?: string;
}

export interface DiscoveryTaskPayload {
  id: string;
  name: string;
  url?: string | null;
  status: DiscoveryStage | "Failed";
  review?: {
    name: string;
    url: string;
    location?: string | null;
    existing_id?: string | null;
  } | null;
  error?: string | null;
}

export interface ApiErrorBody {
  detail?: string;
  error_code?: string;
  retryable?: boolean;
  link_confirmation_required?: boolean;
  email?: string;
  link_token?: string;
  csrf_token?: string;
}

export class SessionExpiredError extends Error {
  constructor(message = "Your session expired. Please sign in again.") {
    super(message);
    this.name = "SessionExpiredError";
  }
}

export class LinkConfirmationRequiredError extends Error {
  readonly challenge: LinkConfirmationChallenge;

  constructor(challenge: LinkConfirmationChallenge) {
    super(challenge.detail);
    this.name = "LinkConfirmationRequiredError";
    this.challenge = challenge;
  }
}

export const EMPLOYMENT_TYPE_OPTIONS: readonly string[] = [
  "Full-time",
  "Intern",
  "Co-op",
  "Contract",
  "Part-time",
];

export const COMPANY_AVATAR_COLORS: readonly string[] = [
  "#1764d9",
  "#6551d9",
  "#00866d",
  "#db4840",
  "#202636",
  "#c2591b",
];

export function companyAvatarColor(companyId: string): string {
  const sum = Array.from(companyId).reduce((acc, ch) => acc + ch.charCodeAt(0), 0);
  return COMPANY_AVATAR_COLORS[sum % COMPANY_AVATAR_COLORS.length];
}

export function isValidHttpUrl(value: string): boolean {
  try {
    const parsed = new URL(value);
    return (
      /^https?:$/.test(parsed.protocol) &&
      parsed.hostname.includes(".") &&
      !parsed.username &&
      !parsed.password
    );
  } catch {
    return false;
  }
}

export function runtimeConfig(): { apiBaseUrl?: string; googleClientId?: string } {
  const win = globalThis as unknown as {
    __JPT_CONFIG__?: { apiBaseUrl?: string; googleClientId?: string };
  };
  return win.__JPT_CONFIG__ ?? {};
}
