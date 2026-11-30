from migen import *
from migen.genlib.fifo import *
from migen.genlib.cdc import *
from migen.fhdl.specials import Tristate

import litex
from litex.soc.interconnect import wishbone

class MC68040_FSM(Module):
    def __init__(self, soc, wb, dram_native, cd_cpu="cpu", trace_inst_fifo = None, use_leds = True):

        platform = soc.platform

        sync_cpu = getattr(self.sync, cd_cpu)
        
        # 68040
        A = platform.request("A_3v3") # 32 # address, I[O]
        D = platform.request("D_3v3") # 32 # data, IO
        RW_n = platform.request("rw_3v3_n") #  direction of bus transfer with respect to the main processor, I [three-state, high read, write low]
        SIZ = platform.request("siz_3v3") # 2, I
        # CIOUT_n = platform.request("ciout_3v3_n") # cache inhibit out (from cpu), I
        TBI_n = platform.request("tbi_3v3_n") # Transfer Burst Inhibit, O
        TIP_CPU_n = platform.request("tip_cpu_3v3_n") #  I
        TA_n = platform.request("ta_3v3_n") # Transfer Acknowledge, O
        TEA_n = platform.request("tea_3v3_n") # Transfer Error Acknowledge, O
        TS_n = platform.request("ts_3v3_n") # Transfer Start, I
        TT = platform.request("tt_3v3") # 2, I
        TM = platform.request("tm_3v3") # 3 Transfer Modifier , I
        MI_n = platform.request("mi_3v3_n") # Memory Inhibit, I

        A_i = Signal(32)
        #A_latch = Signal(32)
        self.comb += [ A_i.eq(A) ]
        
        D_i = Signal(32)
        D_o = Signal(32)
        D_oe = Signal(reset = 0)
        self.specials += Tristate(D, D_o, D_oe, D_i)

        D_rev_i = Signal(32)
        D_rev_o = Signal(32)

        # ugly byte reversal, invert endianess to match NuBusFPGA ...
        self.comb += [
            D_rev_i[ 0: 8].eq(D_i[24:32]),
            D_rev_i[ 8:16].eq(D_i[16:24]),
            D_rev_i[16:24].eq(D_i[ 8:16]),
            D_rev_i[24:32].eq(D_i[ 0: 8]),
            
            D_o[ 0: 8].eq(D_rev_o[24:32]),
            D_o[ 8:16].eq(D_rev_o[16:24]),
            D_o[16:24].eq(D_rev_o[ 8:16]),
            D_o[24:32].eq(D_rev_o[ 0: 8]),
        ]
        
        RW_i_n = Signal(1)
        self.comb += [ RW_i_n.eq(RW_n) ]
        
        SIZ_i = Signal(2)
        self.comb += [ SIZ_i.eq(SIZ) ]
        
        TM_i = Signal(3)
        self.comb += [ TM_i.eq(TM) ]
        
        TT_i = Signal(2)
        self.comb += [ TT_i.eq(TT) ]
        
        TS_i_n = Signal()
        self.comb += [ TS_i_n.eq(TS_n) ]
        
        TIP_CPU_i_n = Signal()
        self.comb += [ TIP_CPU_i_n.eq(TIP_CPU_n) ]

        MI_i_n = Signal()
        self.comb += [ MI_i_n.eq(MI_n) ]
        
        
        #CIOUT_i_n = Signal(1)
        #self.comb += [ CIOUT_i_n.eq(CIOUT_n) ]

        # force tristate
        TEA_i_n = Signal(1)
        TEA_o_n = Signal(1, reset = 1)
        TEA_oe = Signal(reset = 0)
        self.specials += Tristate(TEA_n, TEA_o_n, TEA_oe, TEA_i_n)

        # force tristate
        TA_i_n = Signal(1)
        TA_o_n = Signal(1, reset = 1)
        TA_oe = Signal(reset = 0)
        self.specials += Tristate(TA_n, TA_o_n, TA_oe, TA_i_n)

        # force tristate
        TBI_i_n = Signal(1)
        TBI_o_n = Signal(1, reset = 1)
        TBI_oe = Signal(reset = 0)
        self.specials += Tristate(TBI_n, TBI_o_n, TBI_oe, TBI_i_n)

        # 23 first bits not rewritten (8 MiB)
        # address rewriting (slot)
        slot_processed_ad = Signal(32)
        self.comb += [
            If(~A_i[23], # first 8 MiB of slot space: remap to last 8 Mib of SDRAM
               slot_processed_ad[23:32].eq(Cat(Signal(1, reset=1), Signal(8, reset = 0x8f))), # 0x8f8...
            ).Else( # second 8 MiB: direct access
                slot_processed_ad[23:32].eq((Cat(Signal(1, reset=1), Signal(8, reset = 0xf0)))), # 24 bits, a.k.a 22 bits of words
            )
        ]

        # address rewriting (mem)
        mem_processed_ad = Signal(32)
        self.comb += [
            #mem_processed_ad[23:27].eq(A_i[23:27]),
            #mem_processed_ad[27:32].eq(Signal(5, reset=0x10)), # 0x80 >> 3 == 0x10
            mem_processed_ad[23:28].eq(A_i[23:28]),
            mem_processed_ad[28:32].eq(Signal(4, reset=0x8)), # 0x80 >> 4 == 0x8
            ##mem_processed_ad[23:26].eq(A_i[23:26]),
            ##mem_processed_ad[26:32].eq(Signal(6, reset=0x20)), # 0x80 >> 2 == 0x20
        ]

        # address rewriting (superslot)
        superslot_processed_ad = Signal(32)
        self.comb += [
            superslot_processed_ad[23:28].eq(A_i[23:28]),
            superslot_processed_ad[28:32].eq(Signal(4, reset=0x8)), # 0x80 >> 4 == 0x8
        ]

        # selection logic
        my_slot_space = Signal()
        self.comb += [ my_slot_space.eq((A_i[24:32] == 0xFE)) ] # fixme: abstract slot $E
        
        my_mem_space = Signal()
        # As soon as I enable this at $2000_0000 to $2FFF_FFFF, some "chimes of death" occur...
        # So djMEMC basically has 10 banks of up to 64 MiB, and checks for all of them
        # on every systems, so from $0000_0000 to $27FF_FFFF
        # So presumably we can live at $3000_0000
        # However, the ROM code hardwires the 10 banks, and there's some configuration done to djMEMC
        # So adding extra banks isn't going to be obvious...
        # Also are we ASC-based ? That would mean SoundBuffer in high RAM, which we may interfere with due to higher read latency...
        #self.comb += [ my_mem_space.eq(MI_i_n & (A_i[28:32] == 0x3)) ] # 0x30 >> 4 == 0x3 # only 256 MiB
        self.comb += [ my_mem_space.eq(MI_i_n & 0), ]
        
        my_superslot_space = Signal()
        self.comb += [ my_superslot_space.eq((A_i[28:32] == 0xE)) ] # 0xE0 >> 4 == 0xE # fixme: abstract slot $E
        
        my_device_space = Signal() # all three above

        # more selection logic
        processed_ad = Signal(32)
        self.comb += [
            processed_ad[ 0:23].eq(A_i[ 0:23]),
            If(my_slot_space,
               processed_ad[23:32].eq(slot_processed_ad[23:32]),
            ).Elif(my_mem_space,
                   processed_ad[23:32].eq(mem_processed_ad[23:32]),
            ).Elif(my_superslot_space,
                   processed_ad[23:32].eq(superslot_processed_ad[23:32]),
            ).Else(
                processed_ad[23:32].eq(A_i[23:32]),
            ),
            my_device_space.eq(my_slot_space | my_mem_space | my_superslot_space),
        ]

        # The bridge: every access the FSM accepts, single or line (burst), read or write,
        # goes in bus order into one request FIFO (CPU -> sys), executed in order on the
        # sys side; read answers come back through one data FIFO (sys -> CPU). The FIFOs
        # do the clock-domain crossing, and the single queue gives the ordering (a read
        # can't overtake an earlier posted write, whatever the path), so no status has
        # to cross back to the CPU domain.
        # A line (burst) is one entry: its four long words are collected first.
        # For a single write, the data is the last long word (data[96:128]).
        req_fifo_layout = [
            ("adr", 32),
            ("data", 128),
            ("sel", 4),   # single accesses
            ("we", 1),
            ("line", 1),  # 16-byte line: DRAM through the native port, else (writes) 4 wishbone writes
        ]
        data_fifo_layout = [
            ("data", 128), # line, or a single long word in data[0:32]
        ]
        self.submodules.req_fifo = req_fifo = ClockDomainsRenamer({"read": "sys", "write": cd_cpu})(AsyncFIFOBuffered(width=layout_len(req_fifo_layout), depth=16))
        self.submodules.data_fifo = data_fifo = ClockDomainsRenamer({"read": cd_cpu, "write": "sys"})(AsyncFIFOBuffered(width=layout_len(data_fifo_layout), depth=4))
        req_fifo_dout = Record(req_fifo_layout)
        self.comb += req_fifo_dout.raw_bits().eq(req_fifo.dout)
        req_fifo_din = Record(req_fifo_layout)
        self.comb += req_fifo.din.eq(req_fifo_din.raw_bits())
        data_fifo_dout = Record(data_fifo_layout)
        self.comb += data_fifo_dout.raw_bits().eq(data_fifo.dout)
        data_fifo_din = Record(data_fifo_layout)
        self.comb += data_fifo.din.eq(data_fifo_din.raw_bits())

        self.submodules.slave_fsm = slave_fsm = ClockDomainsRenamer(cd_cpu)(FSM(reset_state="Reset"))

        burst_counter = Signal(2)
        burst_buffer = Signal(128)

        # line reads that go to DRAM (framebuffer in the lower half of the slot space, superslot);
        # other line reads are answered as a single long word with TBI (no burst)
        line_read_mem = Signal()
        self.comb += line_read_mem.eq(my_superslot_space | (my_slot_space & ~A_i[23]))

        # request FIFO inputs, from the bus only (the address & co. stay valid during the
        # whole transfer); the FSM only strobes the FIFO
        self.comb += [ req_fifo_din.adr.eq(processed_ad), # lines are aligned
                       req_fifo_din.data.eq(Cat(burst_buffer[0:96], D_rev_i)), # beats 0-2 collected, last one live
                       req_fifo_din.we.eq(~RW_i_n),
                       req_fifo_din.line.eq((SIZ_i == 0x3) & (~RW_i_n | line_read_mem)),
                       Case(SIZ_i, {
                           0x0: [ # long word
                              req_fifo_din.sel.eq(0xF),
                           ],
                           0x1: [ # byte
                               Case(processed_ad[0:2], {
                                   0x0: [
                                       req_fifo_din.sel.eq(0x1),
                                   ],
                                   0x1: [
                                       req_fifo_din.sel.eq(0x2),
                                   ],
                                   0x2: [
                                       req_fifo_din.sel.eq(0x4),
                                   ],
                                   0x3: [
                                       req_fifo_din.sel.eq(0x8),
                                   ],
                               }),
                           ],
                           0x2: [ # word
                               Case(processed_ad[1:2], {
                                   0x0: [
                                       req_fifo_din.sel.eq(0x3),
                                   ],
                                   0x1: [
                                       req_fifo_din.sel.eq(0xC),
                                   ],
                               }),
                           ],
                           0x3: [ # line
                               req_fifo_din.sel.eq(0xF),
                           ],
                       }),
        ]

        finishing = Signal()
        
        slave_fsm.act("Reset",
                      NextState("Idle")
        )
        slave_fsm.act("Idle",
                      NextValue(finishing, 0), # technically we should only drive for one-half cycle... use clock signal?
                      D_oe.eq(0),
                      TA_oe.eq(finishing & ClockSignal(cd_cpu)),
                      TA_o_n.eq(1),
                      TEA_oe.eq(finishing & ClockSignal(cd_cpu)),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(finishing & ClockSignal(cd_cpu)),
                      TBI_o_n.eq(1),
                      # nothing of ours is outstanding: whatever is in the data FIFO is garbage, drop it
                      data_fifo.re.eq(data_fifo.readable),
                      If(my_device_space & ~TS_i_n & ~RW_i_n & SIZ_i[0] & SIZ_i[1], # Burst write: collect the line, then queue it
                             TA_oe.eq(1),
                             TA_o_n.eq(1),
                             TEA_oe.eq(1),
                             TEA_o_n.eq(1),
                             TBI_oe.eq(1),
                             TBI_o_n.eq(1),
                             NextValue(burst_counter, 0), # '040 burst are aligned
                             If(req_fifo.writable, # only we write to it, so the room is still there at the last beat
                                NextState("BurstWrite"),
                             ).Else(
                                NextState("DelayBurstWrite"),
                             )
                      ).Elif(line_read_mem & ~TS_i_n & RW_i_n & SIZ_i[0] & SIZ_i[1], # Burst read to (FB) memory
                             TA_oe.eq(1),
                             TA_o_n.eq(1),
                             TEA_oe.eq(1),
                             TEA_o_n.eq(1),
                             TBI_oe.eq(1),
                             TBI_o_n.eq(1),
                             NextValue(burst_counter, 0), # '040 burst are aligned
                             If(req_fifo.writable,
                                req_fifo.we.eq(1),
                                NextState("BurstReadWait"),
                             ).Else(
                                 NextState("DelayBurstRead"),
                             )
                      ).Elif((my_device_space & ~TS_i_n & RW_i_n), # non-burst or non-memory Read
                             TA_oe.eq(1),
                             TA_o_n.eq(1),
                             TEA_oe.eq(1),
                             TEA_o_n.eq(1),
                             TBI_oe.eq(1),
                             TBI_o_n.eq(1),
                             NextValue(burst_counter, 0),
                             If(req_fifo.writable,
                                req_fifo.we.eq(1),
                                NextState("ReadWaitData"),
                             ).Else( # TS_i_n is asserted for only 1 cycle, so need to remember
                                 NextState("DelayRead"),
                             ),
                      ).Elif((my_device_space & ~TS_i_n & ~RW_i_n), # non-burst Write
                             TA_oe.eq(1),
                             TA_o_n.eq(1),
                             TEA_oe.eq(1),
                             TEA_o_n.eq(1),
                             TBI_oe.eq(1),
                             TBI_o_n.eq(1),
                             NextValue(burst_counter, 0),
                             NextState("DelayWrite"),
                      )
        )
        slave_fsm.act("DelayRead",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(0),
                      If(req_fifo.writable,
                         req_fifo.we.eq(1),
                         NextState("ReadWaitData"),
                      )
        )
        slave_fsm.act("ReadWaitData",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(1),
                      D_rev_o.eq(data_fifo_dout.data[0:32]),
                      If(data_fifo.readable,
                         data_fifo.re.eq(1),
                         TA_o_n.eq(0), # ACK
                         If (SIZ_i == 0x3, # line
                             TBI_o_n.eq(0), # do not burst here
                         ),
                         NextValue(finishing, 1),
                         NextState("Idle"),
                      )
        )
        slave_fsm.act("DelayWrite",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(0),
                      If(req_fifo.writable,
                         req_fifo.we.eq(1), # write, data live in data[96:128]
                         If(SIZ_i == 0x3,
                            TBI_o_n.eq(0), # don't burst write here
                         ),
                         TA_o_n.eq(0),
                         NextValue(finishing, 1),
                         NextState("Idle"),
                      ),
        )
        slave_fsm.act("DelayBurstWrite",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(0),
                      If(req_fifo.writable,
                         NextState("BurstWrite"),
                      ),
        )
        slave_fsm.act("BurstWrite",
                      TA_oe.eq(1),
                      TA_o_n.eq(0), # always TA here
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(0),
                      NextValue(burst_counter, burst_counter + 1),
                      Case(burst_counter, {
                          0x0: [ NextValue(burst_buffer[ 0: 32], D_rev_i), ],
                          0x1: [ NextValue(burst_buffer[32: 64], D_rev_i), ],
                          0x2: [ NextValue(burst_buffer[64: 96], D_rev_i), ],
                          0x3: [ ], # live, see req_fifo_din.data
                      }),
                      If(burst_counter == 0x3,
                         NextValue(finishing, 1),
                         req_fifo.we.eq(1),
                         NextState("Idle"),
                      )
        )
        slave_fsm.act("DelayBurstRead",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(0),
                      If(req_fifo.writable,
                         req_fifo.we.eq(1),
                         NextState("BurstReadWait"),
                      ),
        )
        slave_fsm.act("BurstReadWait",
                      TA_oe.eq(1),
                      TA_o_n.eq(1),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(1),
                      D_rev_o.eq(data_fifo_dout.data[  0: 32]),
                      If(data_fifo.readable,
                         data_fifo.re.eq(1),
                         NextValue(burst_buffer, data_fifo_dout.data),
                         TA_o_n.eq(0),
                         NextValue(burst_counter, 1), 
                         NextState("BurstRead"),
                      ),
        )
        slave_fsm.act("BurstRead",
                      TA_oe.eq(1),
                      TA_o_n.eq(0),
                      TEA_oe.eq(1),
                      TEA_o_n.eq(1),
                      TBI_oe.eq(1),
                      TBI_o_n.eq(1),
                      D_oe.eq(1),
                      Case(burst_counter, {
                          0x0: D_rev_o.eq(burst_buffer[  0: 32]),
                          0x1: D_rev_o.eq(burst_buffer[ 32: 64]),
                          0x2: D_rev_o.eq(burst_buffer[ 64: 96]),
                          0x3: D_rev_o.eq(burst_buffer[ 96:128]),
                      }),
                      NextValue(burst_counter, burst_counter + 1),
                      If(burst_counter == 0x3,
                         NextValue(finishing, 1),
                         NextState("Idle"),
                      ),
        )

        # sys side: execute the requests strictly in order
        #  - single: wishbone (read answer in data[0:32])
        #  - line in DRAM (main_ram, 0x8xxxxxxx): one 128-bit native access
        #  - line elsewhere (writes only): four wishbone writes
        self.submodules.exec_fsm = exec_fsm = FSM(reset_state="Idle") # sys
        req_mem = Signal()
        self.comb += req_mem.eq(req_fifo_dout.adr[28:32] == 0x8)
        line_ctr = Signal(2)
        self.comb += [
            dram_native.cmd.we.eq(req_fifo_dout.we),
            dram_native.cmd.addr.eq(req_fifo_dout.adr[4:]), # 128 bits (16 bytes)
            dram_native.wdata.data.eq(req_fifo_dout.data),
            dram_native.wdata.we.eq(2**len(dram_native.wdata.we)-1),
        ]
        exec_fsm.act("Idle",
                     If(req_fifo.readable,
                        If(req_fifo_dout.line & req_mem,
                           NextState("NativeCmd"),
                        ).Elif(req_fifo_dout.line & req_fifo_dout.we,
                           NextValue(line_ctr, 0),
                           NextState("WbLine"),
                        ).Else(
                           NextState("WbSingle"),
                        ),
                     ),
        )
        exec_fsm.act("WbSingle",
                     # a read is only issued when there's room for its answer
                     wb.cyc.eq(req_fifo_dout.we | data_fifo.writable),
                     wb.stb.eq(req_fifo_dout.we | data_fifo.writable),
                     wb.we.eq(req_fifo_dout.we),
                     wb.adr.eq(req_fifo_dout.adr[2:32]),
                     wb.dat_w.eq(req_fifo_dout.data[96:128]),
                     wb.sel.eq(req_fifo_dout.sel),
                     If(wb.ack,
                        req_fifo.re.eq(1),
                        data_fifo.we.eq(~req_fifo_dout.we),
                        data_fifo_din.data.eq(wb.dat_r),
                        NextState("Idle"),
                     ),
        )
        exec_fsm.act("WbLine",
                     wb.cyc.eq(1),
                     wb.stb.eq(1),
                     wb.we.eq(1),
                     wb.adr.eq(Cat(line_ctr, req_fifo_dout.adr[4:32])),
                     Case(line_ctr, {
                         0x0: wb.dat_w.eq(req_fifo_dout.data[  0: 32]),
                         0x1: wb.dat_w.eq(req_fifo_dout.data[ 32: 64]),
                         0x2: wb.dat_w.eq(req_fifo_dout.data[ 64: 96]),
                         0x3: wb.dat_w.eq(req_fifo_dout.data[ 96:128]),
                     }),
                     wb.sel.eq(0xF),
                     If(wb.ack,
                        NextValue(line_ctr, line_ctr + 1),
                        If(line_ctr == 0x3,
                           req_fifo.re.eq(1),
                           NextState("Idle"),
                        ),
                     ),
        )
        exec_fsm.act("NativeCmd",
                     dram_native.cmd.valid.eq(1),
                     If(dram_native.cmd.ready,
                        If(req_fifo_dout.we,
                           NextState("NativeWData"),
                        ).Else(
                           NextState("NativeRData"),
                        ),
                     ),
        )
        exec_fsm.act("NativeWData",
                     dram_native.wdata.valid.eq(1),
                     If(dram_native.wdata.ready,
                        req_fifo.re.eq(1),
                        NextState("Idle"),
                     ),
        )
        exec_fsm.act("NativeRData",
                     dram_native.rdata.ready.eq(data_fifo.writable),
                     If(dram_native.rdata.valid & data_fifo.writable,
                        data_fifo.we.eq(1),
                        data_fifo_din.data.eq(dram_native.rdata.data),
                        req_fifo.re.eq(1),
                        NextState("Idle"),
                     ),
        )

        ############## DEBUG DEBUG DEBUG

        # busy LED on the PMod (the PMod may be used by something else, e.g. --sdcard)
        if (use_leds):
            led0 = platform.request("user_led", 0)
            led1 = platform.request("user_led", 1)
            led2 = platform.request("user_led", 2)
            led3 = platform.request("user_led", 3)
            led4 = platform.request("user_led", 4)
            led5 = platform.request("user_led", 5)
            led6 = platform.request("user_led", 6)
            led7 = platform.request("user_led", 7)
        
            self.comb += [
                led0.eq(~slave_fsm.ongoing("Idle")),
                led1.eq(0),
                led2.eq(0),
                led3.eq(0),
                led4.eq(0),
                led5.eq(0),
                led6.eq(0),
                led7.eq(0),
                #led1.eq(slave_fsm.ongoing("DelayRead")),
                #led2.eq(slave_fsm.ongoing("Read")),
                #led3.eq(slave_fsm.ongoing("DelayWrite")),
                #led4.eq(slave_fsm.ongoing("DelayBurstWrite")),
                #led5.eq(slave_fsm.ongoing("BurstWrite")),
                #led6.eq(slave_fsm.ongoing("DelayFBMemBurstWrite") | slave_fsm.ongoing("FBMemBurstWrite")),
                #led7.eq(slave_fsm.ongoing("DelayFBMemBurstReadWait") | slave_fsm.ongoing("FBMemBurstReadWait") | slave_fsm.ongoing("FBMemBurstRead")),
            ]

        # cycle time logic analyzer
        if (False):
            buffer_addr_bits = 25 # 32 MiWords or 128 MiB, 'cause we can!
            buffer_data_bits = 16 # probably overkill ?
            
            check_adr_ctr = Signal(buffer_addr_bits)
            latency = Signal(buffer_data_bits)
            read_or_write = Signal()
            
            self.submodules.write_fifo_check_latency  = write_fifo_check_latency =  ClockDomainsRenamer({"read": "sys",  "write": cd_cpu})(AsyncFIFOBuffered(width=(buffer_data_bits+1+buffer_addr_bits), depth=8))
            from litex.soc.interconnect import wishbone
            wishbone_check = wishbone.Interface(data_width=soc.bus.data_width)
            soc.bus.add_master(name="PDS040BridgeToWishbone_Check_Write", master=wishbone_check)
            # deal with emptying the Write FIFO to the write WB
            self.comb += [ wishbone_check.cyc.eq(write_fifo_check_latency.readable),
                           wishbone_check.stb.eq(write_fifo_check_latency.readable),
                           wishbone_check.we.eq(1),
                           wishbone_check.adr.eq(Signal(30, reset = 0x20000000) | write_fifo_check_latency.dout[buffer_data_bits+1:buffer_data_bits+1+buffer_addr_bits]),
                           wishbone_check.dat_w.eq(write_fifo_check_latency.dout[0:buffer_data_bits] | Cat(Signal(31, reset = 0), write_fifo_check_latency.dout[buffer_data_bits:buffer_data_bits+1])),
                           wishbone_check.sel.eq(0xF),
                           write_fifo_check_latency.re.eq(wishbone_check.ack),
                           write_fifo_check_latency.din.eq(Cat(latency, read_or_write, check_adr_ctr)),
            ]
            record = Signal()
            do_write = Signal()
            timeout = Signal(10) # so we don't overload the wishbone
            sync_cpu += [
                If(timeout,
                   timeout.eq(timeout - 1),
                ),
                If(do_write,
                   do_write.eq(0),
                ),
                If(~TS_i_n & (A_i[30:32] == 0) & (timeout == 0), # start with address in memory range
                   latency.eq(0),
                   record.eq(1),
                   read_or_write.eq(RW_i_n),
                ).Else(
                    latency.eq(latency + 1),
                ),
                If((~TA_i_n | ~TEA_i_n) & record,
                   record.eq(0),
                   do_write.eq(1),
                   check_adr_ctr.eq(check_adr_ctr + 1),
                   timeout.eq(1023),
                ),
            ]
            self.comb += [
                write_fifo_check_latency.we.eq(do_write),
                led7.eq(record),
            ]
            

        if (False and (trace_inst_fifo != None)):
            self.comb += [
                trace_inst_fifo.din.eq(Cat(A_i[24:32], A_i[16:24], A_i[8:16], A_i[0:8])),
                trace_inst_fifo.we.eq(dram_native.rdata.valid),
            ]
        
        if (False and (trace_inst_fifo != None)):
            self.submodules.trace_fsm_1 = trace_fsm_1 = ClockDomainsRenamer(cd_cpu)(FSM(reset_state="Reset"))
            self.submodules.trace_inst_fifo_front = trace_inst_fifo_front = ClockDomainsRenamer(cd_cpu)(SyncFIFOBuffered(width=32, depth=8))

            self.comb += [
                trace_inst_fifo_front.re.eq(trace_inst_fifo.writable),
                trace_inst_fifo.we.eq(trace_inst_fifo_front.readable),
                trace_inst_fifo.din.eq(trace_inst_fifo_front.dout),
            ]
            
            trace_fsm_1.act("Reset",
                          trace_inst_fifo_front.we.eq(0),
                          NextState("Idle")
            )
            trace_fsm_1.act("Idle",
                          trace_inst_fifo_front.we.eq(0),
                          If(~TS_i_n & (A_i[24:32] == 0xfe) & trace_inst_fifo_front.writable & ~RW_i_n,
                          #If(~TIP_CPU_i_n & (A_i[24:32] == 0xfe) & trace_inst_fifo_front.writable & ~RW_i_n,
                             trace_inst_fifo_front.we.eq(1),
                             #trace_inst_fifo_front.din[ 0: 8].eq(Cat(Signal(7, reset = 0), RW_i_n)),  #(A_i[24:32]),
                             #trace_inst_fifo_front.din[ 8:16].eq(A_i[16:24]),
                             #trace_inst_fifo_front.din[16:24].eq(A_i[ 8:16]),
                             #trace_inst_fifo_front.din[24:32].eq(A_i[ 0: 8]),
                             #trace_inst_fifo_front.din.eq(D_rev_i),
                             #NextState("Wait"),
                             #trace_inst_fifo_front.din.eq(D_i),
                             trace_inst_fifo_front.din.eq(A_i),
                             NextState("Data"),
                          )
            )
            trace_fsm_1.act("Data",
                            trace_inst_fifo_front.we.eq(1),
                            trace_inst_fifo_front.din.eq(D_rev_i),
                            NextState("Idle"),
            )
            trace_fsm_1.act("Wait",
                          trace_inst_fifo_front.we.eq(0),
                          If(TS_i_n,
                             NextState("Idle"),
                          )
            )
            
        if (False and (trace_inst_fifo != None)):
            self.submodules.trace_fsm_2 = trace_fsm_2 = ClockDomainsRenamer(cd_cpu)(FSM(reset_state="Reset"))
            
            timeout = Signal(8)
            last = Signal(32)
            
            trace_fsm_2.act("Reset",
                          trace_inst_fifo.we.eq(0),
                          NextState("Idle")
            )
            trace_fsm_2.act("Idle",
                          trace_inst_fifo.we.eq(0),
                          If(slave_fsm.ongoing("Idle"),
                             NextValue(timeout, 255),
                          ).Else(
                              NextValue(timeout, timeout - 1),
                          ),
                          If((timeout == 0) & (processed_ad != last) & trace_inst_fifo.writable,
                             NextValue(last, processed_ad),
                             trace_inst_fifo.we.eq(1),
                             trace_inst_fifo.din[ 0: 8].eq(processed_ad[24:32]),
                             trace_inst_fifo.din[ 8:16].eq(processed_ad[16:24]),
                             trace_inst_fifo.din[16:24].eq(processed_ad[ 8:16]),
                             trace_inst_fifo.din[24:32].eq(processed_ad[ 0: 8]),
                          )
            )
            
