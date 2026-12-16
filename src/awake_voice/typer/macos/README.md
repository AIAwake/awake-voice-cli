# macOS dictation

Hold F2 to dictate, then release it to deliver the final text. Use Fn-F2
(or Globe-F2) if your keyboard sends a media-control event for F2 alone.
Press Esc to cancel, including while waiting for the final text.

Run the CLI in the interactive macOS user session. Check Accessibility, Input
Monitoring, and Microphone under Privacy & Security in System Settings. The
permission checks report the current state without requesting permissions.

The floating preview leaves keyboard focus in the original app. If the original
field loses focus, its editability is unknown, or direct insertion fails,
`auto` copies the result to the clipboard. In `manual`, press F2 again to copy
or Esc to discard the result. Successful direct insertion leaves the
clipboard unchanged. Windows supports `auto_clear`.
