"use client";
/** MAKING A WORKSPACE (#1783, R3 3.5, `home2`; mock flow 12: `12a-ws-create`, `12b-ws-identity`,
 *  `12c-ws-invite`).
 *
 *    1 · New workspace: a name, what it is for, an optional site (for its logo), and who can see it —
 *        Private (only you), Shared (people you invite, from any org), Open (anyone can find and read
 *        it; only while `open_workspaces` is on).
 *    2 · It is made through the existing doors (`/api/workspace/new` private, `/api/workspace/shared/new`
 *        shared), its README is seeded as a rich front page, and it appears on the home as a card.
 *    3 · Its identity: a standard icon picked from the name and purpose at once (changeable from the
 *        icon on its page); the site's logo, when one is given, is PROPOSED (`propose: true`), a
 *        "needs you" item on the new card the owner accepts or declines.
 *    4 · Invite (shared): an invite link is minted and the invitation emails are DRAFTED in the
 *        person's chat for them to send — nothing goes out on its own. */
import { useState } from "react";
import { Dialog } from "../../../ui-kit/primitives/Dialog";
import { Button } from "../../../ui-kit/primitives/Button";
import { useFeature } from "../../../platform/features";
import { writeWorkspaceFile } from "../../../data/workspaceApi";
import { toast } from "../../../ui-kit/primitives/Toast";
import { signInAgain } from "../../../ui-kit/InlineCard";
import { loadDesktop } from "../desktopApi";
import { askAgent, openDocOnRight } from "./acts";
import { WORKSPACE_IMAGE_CHANGED } from "../../../platform/identity";
import { loadAttention } from "./attentionApi";
import { aimHome } from "./HomeTarget";
import { openWorkspaceView } from "./workspaceView";
import "./home2.css";

export type Visibility = "private" | "shared" | "open";
const SITE = /^(?:https?:\/\/)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?:\/.*)?$/i;
const EMAIL = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/;

/** The seeded front page: the name, what it is for, and the live status of the place. */
export function seedReadme(name: string, purpose: string): string {
  const what = purpose.trim() || "What this workspace is for, in a sentence or two.";
  return `# ${name.trim()}\n\n${what}\n\n{{status}}\n\n## People\n\n{{members}}\n\n## Coming up\n\n{{upcoming}}\n`;
}

/** The front page where the live blocks are not drawn (`home2` off): the same page in plain words. */
export function plainReadme(name: string, purpose: string): string {
  return `# ${name.trim()}\n\n${purpose.trim() || "What this workspace is for, in a sentence or two."}\n`;
}

/** The bare domain of what the person typed as a site, or null. */
export function siteOf(raw: string): string | null {
  const m = SITE.exec(raw.trim());
  return m ? m[1].toLowerCase() : null;
}

/** The addresses in what the person typed (comma, semicolon or space separated), de-duplicated. */
export function emailsOf(raw: string): string[] {
  return [...new Set(raw.split(/[\s,;]+/).map((x) => x.trim().toLowerCase()).filter((x) => EMAIL.test(x)))];
}

async function postJson(url: string, body: unknown, method = "POST"): Promise<{ ok: boolean; status: number; data: Record<string, unknown> }> {
  try {
    const r = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    let data: Record<string, unknown> = {};
    try { data = (await r.json()) as Record<string, unknown>; } catch { data = {}; }
    return { ok: r.ok, status: r.status, data };
  } catch {
    return { ok: false, status: 0, data: {} };
  }
}

/** Make it; answers its slug (the id every later verb uses), or null with the reason toasted. */
export async function createWorkspace(name: string, visibility: Visibility): Promise<string | null> {
  const r = visibility === "private"
    ? await postJson("/api/workspace/new", { name })
    : await postJson("/api/workspace/shared/new", { name });
  const slug = String(r.data.workspace_id ?? r.data.slug ?? "");
  if (!r.ok || !slug) { toast("The workspace couldn't be made just now"); return null; }
  return slug;
}

/** Its identity. A STANDARD ICON is picked at once from its name and purpose (founder 2026-10-18:
 *  "pick icons from a large selection of standard icons at creation unless changed") — the server's
 *  matcher reads the README just written, a small model when no word matched. A site given → its logo
 *  is PROPOSED too, for the owner to accept on the card. */
export async function proposeIdentity(slug: string, _name: string, site: string | null): Promise<void> {
  const route = `/api/workspaces/${encodeURIComponent(slug)}/identity/icon`;
  await postJson(route, { glyph: "auto" }, "PUT");
  if (site) await postJson(route, { site, propose: true }, "PUT");
  if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent(WORKSPACE_IMAGE_CHANGED, { detail: slug }));
}

/** Mint one invite link and ask the agent, IN the chat (a real turn, so its draft shows there), to
 *  draft invitation emails for people with no account here. Nothing is sent. */
export async function draftInvites(slug: string, name: string, emails: string[]): Promise<boolean> {
  if (!emails.length) return false;
  const link = await postJson("/api/workspace/invite-link", { slug, role: "contributor", max_uses: Math.max(emails.length, 1), expires_in_days: 14 });
  const url = typeof link.data.url === "string" ? link.data.url : "";
  askAgent(`Draft an invitation email (a Gmail draft — do not send it) to each of ${emails.join(", ")} `
    + `inviting them to the workspace "${name}"${url ? ` with this join link: ${url}` : ""}. Keep it short, `
    + `in my voice, show me the draft here, and tell me in one line where the drafts are.`,
    { display: `Draft an invite to ${name} for ${emails.join(", ")}` });
  return true;
}

/** One invite the server made: what it says happened, and the link when it is the inviter's to pass on. */
export type MadeInvite = { email: string; said: string; link: string };
export type InviteOutcome = { added: string[]; already: string[]; outside: string[]; failed: string[]; made: MadeInvite[];
  /** this browser's credential may not change members: the person has to sign in again */
  signIn?: boolean;
  /** the server's own words for the last refusal, when it gave any */
  why?: string };

/** agent-api's refusals of a caller that is not a person's session (`require_session_credential`). */
const NEEDS_SESSION = new Set(["members_need_the_person", "invite_needs_the_person"]);
function needsSignIn(r: { status: number; data: Record<string, unknown> }): boolean {
  if (r.status === 401) return true;
  const d = r.data.detail as { reason?: unknown } | null | undefined;
  return r.status === 403 && !!d && typeof d === "object" && NEEDS_SESSION.has(String(d.reason));
}

/** Invite one address through the server's own invite, which mails the fixed template where this
 *  deployment delivers mail and answers with the link where it does not. No agent turn. */
async function serverInvite(slug: string, email: string, out: InviteOutcome): Promise<void> {
  const r = await postJson("/api/workspace/invite", { slug, email, role: "contributor" });
  if (r.ok) out.made.push({ email, said: String(r.data.said ?? `Invited ${email}.`), link: typeof r.data.link === "string" ? r.data.link : "" });
  else refused(out, email, r);
}

function refused(out: InviteOutcome, email: string, r: { status: number; data: Record<string, unknown> }): void {
  out.failed.push(email);
  if (needsSignIn(r)) out.signIn = true;
  else if (typeof r.data.detail === "string") out.why = r.data.detail;
}

/** INVITE (JTBD-1): somebody who already has an account is ADDED, through the workspace membership
 *  path (they get an in-app notice and the workspace shows on their home). Only an address with no
 *  account gets an email invite: drafted by the agent in the chat, or made by the server
 *  (`byServer`, the layout without `home2`). */
export async function inviteMembers(slug: string, name: string, emails: string[], opts: { byServer?: boolean } = {}): Promise<InviteOutcome> {
  const out: InviteOutcome = { added: [], already: [], outside: [], failed: [], made: [] };
  for (const email of emails) {
    const r = await postJson("/api/workspace/members/add", { workspace: slug, person: email, role: "write" });
    if (r.ok) (r.data.already_member ? out.already : out.added).push(email);
    else if (r.status === 404 && opts.byServer) await serverInvite(slug, email, out);
    else if (r.status === 404) out.outside.push(email);
    else refused(out, email, r);
  }
  if (out.outside.length) await draftInvites(slug, name, out.outside);
  return out;
}

function inviteSentence(r: InviteOutcome, name: string): string {
  const parts: string[] = [];
  if (r.added.length) parts.push(`${r.added.join(", ")} ${r.added.length === 1 ? "is" : "are"} now in ${name}`);
  if (r.already.length) parts.push(`${r.already.join(", ")} ${r.already.length === 1 ? "was" : "were"} already in it`);
  if (r.outside.length) parts.push(`an email invite for ${r.outside.join(", ")} is being drafted in your chat, nothing is sent`);
  if (r.failed.length) parts.push(`${r.failed.join(", ")} could not be added${r.signIn ? ": sign in again first" : r.why ? `: ${r.why}` : " just now"}`);
  return parts.join("; ");
}

export function NewWorkspaceDialog({ open, onClose, onMade }: { open: boolean; onClose: () => void;
  /** it exists now: the host reads its lists of workspaces again */
  onMade?: (slug: string) => void }) {
  const openOn = useFeature("open_workspaces");
  const home2 = useFeature("home2");
  const [name, setName] = useState("");
  const [purpose, setPurpose] = useState("");
  const [site, setSite] = useState("");
  const [vis, setVis] = useState<Visibility>("shared");
  const [busy, setBusy] = useState(false);
  const [made, setMade] = useState<{ slug: string; name: string } | null>(null);
  const reset = () => { setName(""); setPurpose(""); setSite(""); setVis("shared"); setMade(null); setBusy(false); };
  const close = () => { reset(); onClose(); };
  const create = async () => {
    const n = name.trim();
    if (!n || busy) return;
    setBusy(true);
    if (vis === "open") return;
    const slug = await createWorkspace(n, vis);
    if (!slug) { setBusy(false); return; }
    try { await writeWorkspaceFile("README.md", (home2 ? seedReadme : plainReadme)(n, purpose), { slug }); } catch { /* the template README stays */ }
    await proposeIdentity(slug, n, siteOf(site));
    onMade?.(slug);
    if (home2) {
      await loadDesktop({ force: true });
      void loadAttention({ force: true });
      aimHome(slug);
      void openWorkspaceView({ slug, name: n });
    } else {
      aimHome(slug);
      openDocOnRight(slug, "README.md", n);
    }
    setBusy(false);
    if (vis === "private") { toast(`${n} is ready`); close(); return; }
    setMade({ slug, name: n });
  };
  if (made) return <InviteDialog open={open} slug={made.slug} name={made.name} onClose={close} />;
  return (
    <Dialog open={open} onClose={close} title="New workspace" footer={<>
      <Button onClick={close}>Cancel</Button>
      <Button variant="primary" disabled={!name.trim() || busy} onClick={() => void create()}>{busy ? "Making…" : "Create"}</Button></>}>
      <label className="vx-nw-field"><span>Name</span>
        <input autoFocus data-autofocus value={name} onChange={(e) => setName(e.target.value)} maxLength={80} aria-label="Name"
          onKeyDown={(e) => { if (e.key === "Enter") void create(); }} /></label>
      <label className="vx-nw-field"><span>What is it for? <small>optional</small></span>
        <input value={purpose} onChange={(e) => setPurpose(e.target.value)} maxLength={300} aria-label="What is it for" /></label>
      <label className="vx-nw-field"><span>Company or project site <small>optional — for its logo</small></span>
        <input value={site} onChange={(e) => setSite(e.target.value)} placeholder="example.com" aria-label="Site" /></label>
      <fieldset className="vx-nw-vis"><legend>Who can see it</legend>
        {([["private", "Private", "Only you"], ["shared", "Shared", "People you invite, from any org"],
          ...(openOn ? [["open", "Open", "Anyone can find and read it; people join to take part — making one opens with the directory, not yet here"]] : [])] as [Visibility, string, string][]).map(([v, label, sub]) => (
          <label key={v} className="vx-nw-opt" data-on={vis === v ? "" : undefined} data-disabled={v === "open" ? "" : undefined}>
            {/* OPEN has no creating door yet (the directory reads open workspaces; nothing makes one):
                shown so the choice is known, never silently made shared instead */}
            <input type="radio" name="vx-nw-vis" value={v} checked={vis === v} disabled={v === "open"} onChange={() => setVis(v)} />
            <span><b>{label}</b><small>{sub}</small></span></label>))}
      </fieldset>
    </Dialog>
  );
}

/** Invite people to a shared workspace: accounts are added in-app; other addresses get a drafted email. */
export function InviteDialog({ open, slug, name, onClose, onInvited }: { open: boolean; slug: string; name: string; onClose: () => void;
  /** the roster may have changed: the host reads it again */
  onInvited?: () => void }) {
  const [emails, setEmails] = useState("");
  const [busy, setBusy] = useState(false);
  const [made, setMade] = useState<{ invites: MadeInvite[]; rest: string } | null>(null);
  const [problem, setProblem] = useState<{ said: string; signIn: boolean } | null>(null);
  const home2 = useFeature("home2");
  const n = emailsOf(emails).length;
  const close = () => { setEmails(""); setBusy(false); setMade(null); setProblem(null); onClose(); };
  const invite = async () => {
    const list = emailsOf(emails);
    if (!list.length) return;
    setBusy(true);
    setProblem(null);
    const out = await inviteMembers(slug, name, list, { byServer: !home2 });
    onInvited?.();
    // A LINK IS SHOWN, NEVER TOASTED: it is returned once, and the inviter may have to pass it on.
    if (out.made.length) { setMade({ invites: out.made, rest: inviteSentence(out, name) }); setBusy(false); return; }
    // NOT INVITED STAYS ON SCREEN: a toast over a closed form reads as done. The addresses that
    // failed are left in the field to send again.
    if (out.failed.length) {
      setEmails(out.failed.join(", "));
      setProblem({ said: inviteSentence(out, name), signIn: !!out.signIn });
      setBusy(false);
      return;
    }
    toast(inviteSentence(out, name));
    close();
  };
  if (made) return (
    <Dialog open={open} onClose={close} title={`Invited to ${name}`} footer={<Button variant="primary" onClick={close}>Done</Button>}>
      {made.invites.map((m) => <div key={m.email} className="vx-nw-field" data-invite-made={m.email}>
        <span>{m.said}</span>
        {m.link && <input readOnly value={m.link} aria-label={`Invite link for ${m.email}`} onFocus={(e) => e.currentTarget.select()} />}
      </div>)}
      {made.rest && <p className="vx-nw-note">{made.rest}</p>}
    </Dialog>
  );
  return (
    <Dialog open={open} onClose={close} title={`Invite to ${name}`} footer={<>
      <Button onClick={close}>Not now</Button>
      <Button variant="primary" disabled={!n || busy} onClick={() => void invite()}>{n > 1 ? `Invite ${n}` : "Invite"}</Button></>}>
      <label className="vx-nw-field"><span>People</span>
        <input autoFocus data-autofocus value={emails} onChange={(e) => setEmails(e.target.value)} placeholder="name@company.com, …" aria-label="People to invite" /></label>
      <p className="vx-nw-note">People already on Vexa are added now and see it on their home. {home2 ? "Anyone else gets an email invite, drafted in your chat for you to send." : "Anyone else gets an invite link for their address."}</p>
      {problem && <div role="alert" className="vx-nw-field"><span>{problem.signIn
        ? "Nobody was invited. This browser's sign-in can't change who is in a workspace. Sign in again, then add them."
        : problem.said}</span>
        {problem.signIn && <Button variant="primary" onClick={signInAgain}>Sign in again</Button>}</div>}
    </Dialog>
  );
}
