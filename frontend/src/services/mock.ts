import {
  Expired,
  validUrl,
  type Company,
  type Service,
  type Task,
  type Review,
  type Stage,
} from "./types.ts";
const samples = `Google google.com/about/careers
Stripe stripe.com/jobs
Spotify lifeatspotify.com
Figma figma.com/careers
Microsoft careers.microsoft.com
Netflix jobs.netflix.com
Airbnb careers.airbnb.com
Notion notion.com/careers
Adobe careers.adobe.com
Amazon amazon.jobs
Apple apple.com/careers
Asana asana.com/jobs
Atlassian atlassian.com/company/careers
Canva lifeatcanva.com
Cloudflare cloudflare.com/careers
Coinbase coinbase.com/careers
Datadog careers.datadoghq.com
Dropbox jobs.dropbox.com
GitHub github.careers
Linear linear.app/careers
LinkedIn careers.linkedin.com
Meta metacareers.com
Nvidia nvidia.com/en-us/about-nvidia/careers
OpenAI openai.com/careers
Pinterest pinterestcareers.com
Reddit redditinc.com/careers
Shopify shopify.com/careers
Slack slack.com/careers
Uber uber.com/careers
Vercel vercel.com/careers
Zoom careers.zoom.us`
  .split("\n")
  .map((row) => {
    const [name, site] = row.split(" ");
    return { id: name.toLowerCase(), name, url: "https://" + site };
  });
export const preview = {
  mine: samples.slice(0, 3),
  others: samples.slice(3, 12),
};
const key = "jpt.demo.v1";
type Job = Task & { start: number; review: Review; done?: string };
type Data = {
  signed: boolean;
  ids: string[];
  companies: Company[];
  jobs: Record<string, Job>;
};
const save = (data: Data) => localStorage.setItem(key, JSON.stringify(data));
function read(): Data {
  return (
    JSON.parse(localStorage.getItem(key) ?? "null") ?? {
      signed: false,
      ids: ["google", "stripe", "spotify"],
      companies: samples,
      jobs: {},
    }
  );
}
async function data(signal?: AbortSignal) {
  await new Promise<void>((resolve, reject) => {
    const timer = setTimeout(resolve, 220);
    signal?.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        reject(signal.reason);
      },
      { once: true },
    );
  });
  signal?.throwIfAborted();
  const d = read();
  if (!d.signed) throw new Expired("Session expired. Please sign in again.");
  return d;
}
function follow(d: Data, id: string) {
  const c = d.companies.find((c) => c.id === id);
  if (!c) throw Error("Company unavailable. Refresh and try again.");
  if (!d.ids.includes(id)) d.ids.push(id);
  save(d);
  return c;
}
function check(j: Job): Stage {
  if (!j || Date.now() - j.start > 3600000 || /^expired$/i.test(j.name))
    throw Error("Task expired. Please start again.");
  if (j.done) return "Completed";
  const age = Date.now() - j.start;
  if (age < 800) return "Queued";
  if (age < 1900 || /^timeout$/i.test(j.name)) return "Processing";
  if (/^fail$/i.test(j.name) || j.url?.includes("/invalid"))
    throw Error(
      "Verification failed. Check the name or enter a different careers URL.",
    );
  return "Awaiting confirmation";
}
function ready(j: Job) {
  if (!["Awaiting confirmation", "Completed"].includes(check(j)))
    throw Error("Verification still pending.");
  return j.review;
}
export const mock: Service = {
  async current() {
    return read().signed
      ? { id: "demo", name: "Alex Morgan", email: "alex@example.com" }
      : null;
  },
  async google() {
    save({ ...read(), signed: true });
  },
  async logout() {
    save({ ...read(), signed: false });
  },
  async subscriptions() {
    const d = await data();
    return d.companies.filter((c) => d.ids.includes(c.id));
  },
  async discover() {
    const d = await data(),
      pool = d.companies.filter((c) => !d.ids.includes(c.id));
    for (let i = pool.length - 1; i > 0; i--) {
      const k = Math.floor(Math.random() * (i + 1));
      [pool[i], pool[k]] = [pool[k], pool[i]];
    }
    return pool.slice(0, 9);
  },
  async search(query, signal) {
    const d = await data(signal),
      q = query.trim().toLowerCase();
    const rank = (c: Company) =>
      c.name.toLowerCase() === q
        ? 0
        : c.name.toLowerCase().startsWith(q)
          ? 1
          : 2;
    return q
      ? d.companies
          .filter(
            (c) => !d.ids.includes(c.id) && c.name.toLowerCase().includes(q),
          )
          .sort((a, b) => rank(a) - rank(b))
          .slice(0, 6)
      : [];
  },
  async subscribe(id) {
    return follow(await data(), id);
  },
  async unsubscribe(id) {
    const d = await data();
    d.ids = d.ids.filter((x) => x !== id);
    save(d);
  },
  async submit(name, url) {
    const d = await data();
    if (!name.trim() || (url !== undefined && !validUrl(url)))
      throw Error("Check the company name and URL.");
    const task = { id: crypto.randomUUID(), name, url };
    const match = d.companies.find(
      (c) => c.name.toLowerCase() === name.toLowerCase() || c.url === url,
    );
    const review = match
      ? { name: match.name, url: match.url, existingId: match.id }
      : {
          name,
          url: url ?? "https://example.com/careers/" + encodeURIComponent(name),
        };
    d.jobs[task.id] = { ...task, start: Date.now(), review };
    save(d);
    return task;
  },
  async status(id) {
    return check((await data()).jobs[id]);
  },
  async result(id) {
    return ready((await data()).jobs[id]);
  },
  async confirm(id) {
    const d = await data(),
      j = d.jobs[id],
      r = ready(j);
    const existing = j.done ?? r.existingId;
    if (existing) return follow(d, existing);
    if (
      d.companies.some(
        (c) => c.name.toLowerCase() === r.name.toLowerCase() || c.url === r.url,
      )
    )
      throw Error("Company changed. Retry discovery to review the match.");
    const company = { name: r.name, url: r.url, id: crypto.randomUUID() };
    d.companies.push(company);
    j.done = company.id;
    return follow(d, company.id);
  },
};
