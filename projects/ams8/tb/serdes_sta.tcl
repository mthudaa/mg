# Inputs are local paths to the final LibreLane directory, two timing libraries
# at the same process/voltage/temperature and a routed interconnect corner.
set final $::env(FINAL)
set rc $::env(RC)
if {$rc ni {min nom max}} { error "unsupported RC corner" }
read_liberty $::env(STDCELL_LIB)
read_liberty $::env(INVERTER_LIB)
read_verilog $final/nl/serdes8.nl.v
link_design serdes8
read_sdc $final/sdc/serdes8.sdc
read_spef $final/spef/$rc/serdes8.$rc.spef
check_setup -verbose
report_parasitic_annotation -report_unannotated
set failed 0
foreach mode {min max} {
    set through [get_pins u_receiver/out]
    set paths [find_timing_paths -through $through -path_delay $mode]
    if {[llength $paths] == 0} { error "no timed $mode path through the receiver" }
    report_checks -through $through -path_delay $mode -fields {slew capacitance} -digits 5
    report_worst_slack -$mode -digits 5
    report_tns -$mode -digits 5
    if {[sta::worst_slack_cmd $mode] < 0} { set failed 1 }
}
report_check_types -max_slew -max_capacitance -max_fanout -violators
if {$failed} { error "negative slack" }
puts "MG_SETUP_HOLD_PASS"
