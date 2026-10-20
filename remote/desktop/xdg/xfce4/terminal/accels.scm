; romper: Command+V and Command+Shift+C arrive as Ctrl, so paste and copy work
; from a Mac, and Ctrl+C still stops the running program.
(gtk_accel_path "<Actions>/terminal-window/paste" "<Primary>v")
(gtk_accel_path "<Actions>/terminal-window/copy" "<Primary><Shift>c")
