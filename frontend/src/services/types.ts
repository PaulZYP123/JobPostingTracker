export type User = { id: string; email: string; name: string };
export type Candidate = { name: string; url: string; location?: string };
export type Company = Candidate & { id: string };
export type Task = { id: string; name: string; url?: string };
export type Review = Candidate & { existingId?: string };
export type AuthChallenge = { csrfToken: string; nonce: string };
export type Stage =
  | "Queued"
  | "Processing"
  | "Awaiting confirmation"
  | "Completed";
export interface Service {
  restore?(onSession: (user: User | null) => void): Promise<{ mine: Company[]; others: Company[] }>;
  current(): Promise<User | null>;
  authChallenge?(): Promise<AuthChallenge>;
  google(credential?: string): Promise<void>;
  alerts?(enabled?: boolean): Promise<boolean>;
  logout(): Promise<void>;
  subscriptions(): Promise<Company[]>;
  discover(): Promise<Company[]>;
  search(query: string, signal: AbortSignal): Promise<Company[]>;
  subscribe(id: string): Promise<Company>;
  unsubscribe(id: string): Promise<void>;
  submit(name: string, url?: string): Promise<Task>;
  status(id: string): Promise<Stage>;
  result(id: string): Promise<Review>;
  confirm(id: string): Promise<Company>;
}
export class Expired extends Error {}
export function validUrl(value: string) {
  try {
    const u = new URL(value);
    return (
      /^https?:$/.test(u.protocol) &&
      u.hostname.includes(".") &&
      !u.username &&
      !u.password
    );
  } catch {
    return false;
  }
}
