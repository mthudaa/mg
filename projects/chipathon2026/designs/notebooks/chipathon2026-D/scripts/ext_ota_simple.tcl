crashbackups stop
drc off
gds read ota_simple.gds
load ota_simple
expand
select top cell
extract path .
extract no capacitance
extract no coupling
extract no resistance
extract no length
extract all
ext2spice lvs
ext2spice -p . -o ota_simple_lvs.spice
quit -noprompt
