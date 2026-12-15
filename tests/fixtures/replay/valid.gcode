; printer_model_id = N7
; filament_density = 1.24
; filament_type = PLA
G28
M109 S210
G90
M83
;TYPE:External perimeter
G1 X40 Y40 Z0.2
G1 X60 E1
G1 Y60 E1
G1 X40 E1
G1 Y40 E1
M104 S0
