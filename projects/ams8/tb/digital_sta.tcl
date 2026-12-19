# Top-level timing of the constrained digital paths. IP interfaces are
# uncharacterized and data paths crossing them remain unqualified.
set top $::env(TOP)
if {$top ni {dac8_top pll_top sar8_top}} { error "unsupported top" }
set final $::env(FINAL)
set rc $::env(RC)
if {$rc ni {min nom max}} { error "unsupported RC corner" }
read_liberty $::env(STDCELL_LIB)
foreach lib $::env(IP_INTERFACES) { read_liberty $lib }
read_verilog $final/nl/$top.nl.v
link_design $top
read_sdc $final/sdc/$top.sdc
read_spef $final/spef/$rc/$top.$rc.spef
if {$top eq "pll_top"} {
    # Conditional timing model for the programmed, locked divide-by-eight
    # mode. Frequency acquisition and jitter require electrical evidence.
    for {set bit 0} {$bit < 5} {incr bit} {
        set_case_analysis [expr {$bit == 3}] [get_ports [format {divisor[%d]} $bit]]
    }
    create_clock -name osc -period 125.0 [get_pins u_vco/out]
    set_clock_transition 0.15 [get_clocks osc]
    set_clock_uncertainty 0.25 [get_clocks osc]
    # The output forwards osc to a receiver on that same clock. Budget
    # 20% of the 125 ns cycle at the receiver and require zero hold.
    unset_output_delay -clock [get_clocks ref_clk] [get_ports vco]
    set_output_delay -clock osc -max 25.0 [get_ports vco]
    set_output_delay -clock osc -min 0.0 [get_ports vco]
    # Locked-mode contract only. The reset controller must release reset
    # 5..15 ns after a common edge. Keep recovery and removal checks live.
    unset_input_delay -clock [get_clocks ref_clk] [get_ports rst_n]
    set_input_delay -clock ref_clk -min 5.0 [get_ports rst_n]
    set_input_delay -clock ref_clk -max 15.0 [get_ports rst_n]
    create_generated_clock -name feedback -source [get_pins u_vco/out] -edges {15 17 31} [get_pins u_pll.pfd.fb_ff/CLK]
    set_propagated_clock [get_clocks {osc feedback}]
}
check_setup -verbose
report_parasitic_annotation -report_unannotated
foreach mode {min max} {
    set paths [find_timing_paths -path_delay $mode]
    if {[llength $paths] == 0} { error "no constrained $mode path" }
    report_checks -path_delay $mode -fields {slew capacitance} -digits 5
    report_worst_slack -$mode -digits 5
    report_tns -$mode -digits 5
}
report_check_types -max_slew -max_capacitance -max_fanout -violators
puts "MG_DIGITAL_REPORT_COMPLETE"
