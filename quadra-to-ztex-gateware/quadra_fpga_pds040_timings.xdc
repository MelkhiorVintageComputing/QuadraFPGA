# I/O timing of the MC68040 PDS bus ("68040 Direct Slot"), for cpu_clk, when the
# FPGA is a slave on a Macintosh Quadra's bus: QuadraFPGA (quadra-to-ztex V1.0)
# with a ZTex 2.12/2.13 module. Not for bus-master builds (the FPGA would drive
# A/TS/R/W/SIZ/TT/TM and the snoop controls).
#
# pds040_to_fpga_soc.py only copies lines starting with "set" into the build
# (and doubles the braces), so every command here is a single "set..." line;
# comments are for people.
#
# Sources:
#  - M68040UM, section 11 (MC68040 electrical characteristics), 33 MHz column
#    (MC68030_Doc_More_Readable/MC68040UM_split/ac-electrical-specifications.csv,
#    figure-11-03-read-write-timing.md);
#  - M68040UM section 7.4 (byte/word/long-word and line read/write transfers);
#  - Designing Cards and Drivers for the Macintosh Family, 3rd ed., chapter 16
#    (68040 Direct Slot: AUX.CPUCLK, tristate convention, timing considerations).
#
# Clock. Every '040 bus input and output is referenced to the RISING edge of
# BCLK; PCLK (2x BCLK) is internal to the CPU and not on the PDS. AUX.CPUCLK on
# the PDS is "a buffered version of the main processor's bus clock" (DCD3 table
# 16-1). Quadras with this slot run BCLK at 25 MHz (Quadra 700/900, DCD3 ch. 16)
# or 33 MHz (Quadra 950).
# ONE file covers both, constrained at 33 MHz: cpu_clk must be created with a
# 30 ns period (create_clock -period 30.0 -waveform {0.0 15.0}) for these
# numbers to mean anything. Why 33 MHz also covers 25 MHz:
#  - every path below is single-cycle rising-to-rising (or a declared multicycle
#    of the same edges); none uses the falling edge, so a 40 ns clock adds 10 ns
#    to every setup budget and changes no hold check;
#  - CPU output delays (spec 11/13: 25 vs 30 ns at 25 MHz; spec 18: 27 vs 32)
#    grow by 5 ns < 10 ns; CPU input setups (spec 22a/b: 10 vs 10; 22d TBI: 10
#    vs 11; 15 data: 4 vs 5) grow by at most 1 ns < 10 ns;
#  - hold-type numbers: CPU output hold (spec 12/19) is 6.5 ns at 33 MHz and
#    9 ns at 25 MHz (the 33 MHz value is the stricter one); CPU input hold
#    (spec 16: 4, spec 23: 2) is identical in both columns.
# A build that meets these at 33 MHz therefore meets the 25 MHz column at 25 MHz.
#
# Output buffers: the '040 output delays depend on the buffer mode chosen at
# reset (large: terminated 50 ohm lines; small: unterminated, ~5 ns of line
# round trip included). The Quadra's mode is not documented here; Apple's PDS
# limits (DCD3 "Important": unbuffered bus, 40/20 pF loads, no terminations
# mentioned) suggest small buffers, which are also the slower (safer) column:
# SMALL-buffer numbers are used. Large buffers would be 18 ns (spec 11/13) and
# 20 ns (spec 18) at 33 MHz.
#
# Board: on the card, AUX.CPUCLK and every bus signal cross the same
# 74CB3T16211 bus switches (always on), then the ZTex connector and module.
# Routed lengths (quadra-to-ztex.kicad_pcb, 5 V + 3V3 sides, plus module traces
# from usb-fpga-2.13-2.12-io_traces.txt): AUX.CPUCLK 78.7 mm (11.7 + 36.2 +
# 30.8, module B10), bus signals 34.3 .. 116.1 mm (TS 44.0, TA 47.0, TBI 46.8,
# TEA 46.0, R/W 40.0, SIZ 42.3/66.8, A 56..116, D 34..92 mm). At ~6.5 ps/mm
# that is -0.3 .. +0.25 ns of card skew relative to the clock, plus switch
# mismatch: card-side, +-0.5 ns at most.
# The Quadra side is unknown: the PDS bus is unbuffered from the CPU pins, but
# AUX.CPUCLK comes from a clock buffer (series-terminated) whose skew to the
# CPU's own BCLK pin, where the specs apply, is not documented. So, as for the
# IIsi, an allowance (not a measurement) for the skew of a signal relative to
# AUX.CPUCLK at the FPGA pins, used for inputs and, with the same sign
# convention, for outputs (lag of the CPU's view behind the FPGA's clock).
set pds_brd_min -1.5
set pds_brd_max 2.0

# ---------------------------------------------------------------- inputs
# Address, R/W, SIZ, TT, TM, TS, MI, TIP: driven by the CPU from a rising edge,
# valid at most 25 ns after it (spec 11, 13, 14, 43: 6.5/25 ns, small buffers),
# invalid no earlier than 6.5 ns after the next edge (spec 12: 6.5 ns).
# TS is asserted for exactly one BCLK cycle (C1); the FSM (mc68040_fsm.py, Idle)
# decodes TS, A, R/W and SIZ combinationally and acts on the rising edge ending
# C1: next state, request FIFO write strobe and FIFO data (address, sel). That
# single-cycle path is the critical one of the design (see the end).
# Unlike the MC68030 (spec 8: 0 ns), the '040 does guarantee a real output hold,
# so the hold check is kept: nothing here needs a hold false path.
# TT, TM, MI and TIP are requested by the gateware but unused (or optimised
# away), and may not exist in the netlist, hence -quiet (A/TS/R/W/SIZ always
# exist, so the collection is never empty).
set pds_adr_in [get_ports -quiet {A_3v3[*] ts_3v3_n rw_3v3_n siz_3v3[*] tt_3v3[*] tm_3v3[*] mi_3v3_n tip_cpu_3v3_n}]
set_input_delay -clock cpu_clk -max [expr {25.0 + $pds_brd_max}] $pds_adr_in
set_input_delay -clock cpu_clk -min [expr {6.5 + $pds_brd_min}] $pds_adr_in

# Write data: the CPU drives it from the rising edge ending C1 (TS negated) and,
# in a line write, a new long word from each following edge where it sees TA:
# valid at most 27 ns after the edge (spec 18: 6.5/27 ns, small buffers),
# invalid no earlier than 6.5 ns after the next one (spec 19). It is sampled
# on that next edge: by the request FIFO (DelayWrite, single write; BurstWrite
# beat 3) or into burst_buffer (BurstWrite beats 0..2). Every beat changes one
# edge after it is sampled, so this hold is real and must be met.
set pds_data_in [get_ports {D_3v3[*]}]
set_input_delay -clock cpu_clk -max [expr {27.0 + $pds_brd_max}] $pds_data_in
set_input_delay -clock cpu_clk -min [expr {6.5 + $pds_brd_min}] $pds_data_in

# /RESET (rstq_3v3_n) is asynchronous and goes through a MultiReg synchroniser
# (pds040_to_fpga_soc.py): not constrained. BB, BR, BG, NMRQ6 are not requested.

# --------------------------------------------------------------- outputs
# TA, TEA, TBI: '040 synchronous inputs, setup 10 ns before the rising edge
# (spec 22a, 22b, 22d at 33 MHz; TBI is 11 ns at 25 MHz, covered by the 10 ns
# of extra period), hold 2 ns after it (spec 23). The FSM changes them on the
# edge after the one the CPU samples (TA recognised -> Idle: driven high, then
# released), and 2 ns is a hold a flop's clock-to-out through the BUFG and OBUF
# should meet: it is modelled (unlike STERM's 12 ns on the 68030).
set pds_sync_out [get_ports {ta_3v3_n tea_3v3_n tbi_3v3_n}]
set_output_delay -clock cpu_clk -max [expr {10.0 + $pds_brd_max}] $pds_sync_out
set_output_delay -clock cpu_clk -min [expr {-2.0 + $pds_brd_min}] $pds_sync_out

# Read data: latched by the CPU on the rising edge where it recognises TA
# (spec 15: 4 ns setup; spec 16: 4 ns hold). ReadWaitData drives the long word
# with TA, BurstReadWait/BurstRead a new one every edge, so both are real and
# single-cycle. The release (D_oe low on that same edge, back to Idle) is timed
# by the same numbers, which is stricter than spec 17 (CPU drives write data
# 36.5 ns after that edge in a read-then-write).
set pds_data_out [get_ports {D_3v3[*]}]
set_output_delay -clock cpu_clk -max [expr {4.0 + $pds_brd_max}] $pds_data_out
set_output_delay -clock cpu_clk -min [expr {-4.0 + $pds_brd_min}] $pds_data_out

# ------------------------------------------------------------ exceptions
# Input -> TA/TEA/TBI combinational paths, two kinds:
#  - Idle turns on the TA/TEA/TBI drivers (value 1) combinationally from TS and
#    the address decode, during C1. The '040 ignores TA while TS is asserted
#    (Motorola clarification on M68040UM p. 5-9, see MC68040UM_split/README.md;
#    the exception, TA asserted with TS during a burst-inhibited line, cannot
#    happen here: the value driven is 1), the value driven is the negated level the
#    pull-ups already give, and from the edge ending C1 the registered state
#    drives the same thing: only the turn-on time is at stake, never the value;
#  - DelayWrite and ReadWaitData assert TBI with TA from SIZ (line transfer),
#    states entered no earlier than the edge ending C1, with SIZ valid since
#    25 ns after the edge starting C1 and stable for the whole transfer: the
#    first edge where the CPU can sample that TBI is two cycles after SIZ's.
# A two-cycle setup check is therefore the correct requirement for both
# (and it still bounds the Idle turn-on); hold stays on the launch edge.
set_multicycle_path -setup 2 -from $pds_adr_in -to $pds_sync_out
set_multicycle_path -hold 1 -from $pds_adr_in -to $pds_sync_out

# The "finishing" half-cycle: in the cycle after the last TA, Idle drives
# TA/TEA/TBI high while the clock is high (TA_oe = finishing & ClockSignal), the
# DCD3 convention (drive the negated level, release half a cycle later). That
# makes AUX.CPUCLK itself a data input of the OBUFT enables. The turn-on is
# timed through the finishing register (rising edge, the normal path above);
# what remains from the clock pin is the release on the falling edge, which
# Vivado would check against the next rising edge (15 ns minus 12 ns of output
# delay: not meetable, and meaningless) -- releasing a line that is held high by
# its pull-up changes nothing the CPU samples. Not timed.
set_false_path -from [get_ports aux_cpuclk_3v3] -to $pds_sync_out
