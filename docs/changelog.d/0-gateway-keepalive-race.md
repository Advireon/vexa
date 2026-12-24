- **No more stray `503` from a healthy deployment.** The gateway kept idle connections to the services
  behind it for exactly as long as they did, so a request could land on one that was just being closed
  and answer `503`. It now lets go of an idle connection first.
