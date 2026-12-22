- **Teams bots leave when everyone else has gone.** A Teams bot left alone could stay in the meeting
  for hours: Teams keeps its audio stream open in an empty room, and the bot took that for a broken
  audio capture. It now also reads the participant list, and leaves two minutes after the last person
  goes, or after your own `max_time_left_alone`. See [Send a bot](/how-to/send-a-bot).
