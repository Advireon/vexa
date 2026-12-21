- **Adding workspace members works on a compose install.** `make up`, `make all` and `make dev` now mint
  `VEXA_TERMINAL_SESSION_SECRET`; without it every browser sign-in was an ordinary key, and adding or
  inviting people was refused. Sign out and in once after upgrading. The **Add users** form now says
  why an invite was refused instead of closing.
