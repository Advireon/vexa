- **A workspace invite is mailed where flows has no agent domain.** On compose with
  `VEXA_FLOWS_AGENT_API_URL` empty (the default), an invite to an address with no account was reported
  as mailed and never sent. The invite mail now runs in every profile.
