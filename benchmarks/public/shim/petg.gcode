; Synthetic readback fixture only. Do not print.
; layer_height = 0.2
; filament_type = PETG
G28
M109 S210
G90
M83
G1 X40 Y40 Z0.2 F600
G1 X60 E0.7
G1 Y60 E0.7
G1 X40 E0.7
G1 Y40 E0.7
G1 X40 Y40 Z0.4 F600
G1 X60 E0.7
G1 Y60 E0.7
G1 X40 E0.7
G1 Y40 E0.7
M104 S0
