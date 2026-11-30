import os
import argparse
from migen import *
from migen.genlib.fifo import *
from migen.fhdl.specials import Tristate

import litex
from litex.build.generic_platform import *
from litex.build.xilinx.vivado import vivado_build_args, vivado_build_argdict
from litex.soc.integration.soc import *
from litex.soc.integration.soc_core import *
from litex.soc.integration.builder import *
from litex.soc.interconnect import wishbone
from litex.soc.cores.clock import *
from litex.soc.cores.led import LedChaser
import ztex213_pds040
import nubus_to_fpga_export

from litedram.modules import MT41J128M16
from litedram.phy import s7ddrphy

from litedram.frontend.dma import *

from liteeth.phy.rmii import LiteEthPHYRMII

from migen.genlib.cdc import BusSynchronizer, MultiReg
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex.soc.cores.video import VideoS7HDMIPHY
from litex.soc.cores.video import VideoVGAPHY
from litex.soc.cores.video import video_timings
from VintageBusFPGA_Common.goblin_accel import *

# Wishbone stuff
from VintageBusFPGA_Common.cdc_wb import WishboneDomainCrossingMaster
from VintageBusFPGA_Common.fpga_blk_dma import *
from VintageBusFPGA_Common.MacPeriphSoC import *

# CRG ----------------------------------------------------------------------------------------------
class _CRG(Module, AutoCSR):
    def __init__(self, platform, version, sys_clk_freq,
                 goblin=False,
                 pix_clk=0):
        self.clock_domains.cd_sys       = ClockDomain() # 100 MHz PLL, reset'ed by PDS040 (via pll), SoC/Wishbone main clock
        self.clock_domains.cd_sys4x     = ClockDomain(reset_less=True)
        self.clock_domains.cd_sys4x_dqs = ClockDomain(reset_less=True)
        self.clock_domains.cd_idelay    = ClockDomain()
        self.clock_domains.cd_native    = ClockDomain(reset_less=True) # 48MHz native, non-reset'ed (for power-on long delay, never reset, we don't want the delay after a warm reset)
        self.clock_domains.cd_cpu      = ClockDomain() # CPU clock, reset'ed by PDS040
        if (goblin):
            self.clock_domains.cd_hdmi      = ClockDomain()
            self.clock_domains.cd_hdmi5x    = ClockDomain()
            

        # # #
        clk48 = platform.request("clk48")
        ###### explanations from betrusted-io/betrusted-soc/betrusted_soc.py
        # Note: below feature cannot be used because Litex appends this *after* platform commands! This causes the generated
        # clock derived constraints immediately below to fail, because .xdc file is parsed in-order, and the main clock needs
        # to be created before the derived clocks. Instead, we use the line afterwards.
        platform.add_platform_command("create_clock -name clk48 -period 20.8333 [get_nets clk48]")
        # The above constraint must strictly proceed the below create_generated_clock constraints in the .XDC file
        # This allows PLLs/MMCMEs to be placed anywhere and reference the input clock
        self.clk48_bufg = Signal()
        self.specials += Instance("BUFG", i_I=clk48, o_O=self.clk48_bufg)
        self.comb += self.cd_native.clk.eq(self.clk48_bufg)                
        #self.cd_native.clk = clk48
        
        clk_cpu = platform.request("aux_cpuclk_3v3")
        if (clk_cpu is None):
            print(" ***** ERROR ***** Can't find the CPU Clock !!!!\n");
            assert(false)
        self.cd_cpu.clk = clk_cpu
        rst_cpu_n = platform.request("rstq_3v3_n")
        # cd_cpu.rst is generated below, once the sys domain exists
        # Quadras with a PDS run the '040 bus (BCLK, buffered as AUX.CPUCLK) at 25 or 33 MHz:
        # constrain at 33 MHz, which also covers 25 MHz (see quadra_fpga_pds040_timings.xdc)
        platform.add_platform_command("create_clock -name cpu_clk -period 30.0 -waveform {{0.0 15.0}} [get_ports aux_cpuclk_3v3]")
        
        #led = platform.request("user_led", 0)
        #self.comb += [ led.eq(~rst_cpu_n) ]

        num_adv = 0
        num_clk = 0

        self.submodules.pll = pll = S7MMCM(speedgrade=platform.speedgrade)
        #pll.register_clkin(clk48, 48e6)
        pll.register_clkin(self.clk48_bufg, 48e6)
        pll.create_clkout(self.cd_sys,       sys_clk_freq)
        platform.add_platform_command("create_generated_clock -name sysclk [get_pins {{{{MMCME2_ADV/CLKOUT{}}}}}]".format(num_clk))
        num_clk = num_clk + 1
        pll.create_clkout(self.cd_sys4x,     4*sys_clk_freq)
        platform.add_platform_command("create_generated_clock -name sys4xclk [get_pins {{{{MMCME2_ADV/CLKOUT{}}}}}]".format(num_clk))
        num_clk = num_clk + 1
        pll.create_clkout(self.cd_sys4x_dqs, 4*sys_clk_freq, phase=90)
        platform.add_platform_command("create_generated_clock -name sys4x90clk [get_pins {{{{MMCME2_ADV/CLKOUT{}}}}}]".format(num_clk))
        num_clk = num_clk + 1
            
        self.comb += pll.reset.eq(~rst_cpu_n) # | ~por_done 

        # CPU-side reset: /RESET, but also held as long as the sys domain is in reset, plus
        # some CPU clocks. The sys domain is reset through the MMCM, whose clocks stop while
        # it's in reset: sys registers (e.g. the sys side of the async FIFOs of the bus
        # bridge) are frozen, not cleared, until the MMCM restarts and locks, well after
        # /RESET is released. If the CPU side left reset first, it would see the stale
        # sys-side FIFO pointers and the FIFOs would stay out of step (warm reboot: stale
        # read answers, hangs). This also synchronizes the release of /RESET.
        self.clock_domains.cd_cpu_rstgen = ClockDomain(reset_less=True)
        self.comb += self.cd_cpu_rstgen.clk.eq(clk_cpu)
        cpu_rst_req = Signal(reset=1)
        self.specials += MultiReg(~rst_cpu_n | self.cd_sys.rst, cpu_rst_req, odomain="cpu_rstgen", n=2, reset=1)
        cpu_rst_ctr = Signal(4, reset=15)
        cpu_rst = Signal(reset=1)
        self.sync.cpu_rstgen += [
            If(cpu_rst_req,
               cpu_rst_ctr.eq(15),
            ).Elif(cpu_rst_ctr != 0,
               cpu_rst_ctr.eq(cpu_rst_ctr - 1),
            ),
            cpu_rst.eq(cpu_rst_req | (cpu_rst_ctr != 0)),
        ]
        self.comb += self.cd_cpu.rst.eq(cpu_rst)

        platform.add_false_path_constraints(clk48, self.cd_cpu.clk) # FIXME?
        platform.add_false_path_constraints(self.cd_cpu.clk, clk48) # FIXME?
        #platform.add_false_path_constraints(self.cd_sys.clk, self.cd_cpu.clk)
        #platform.add_false_path_constraints(self.cd_cpu.clk, self.cd_sys.clk)
        ##platform.add_false_path_constraints(self.cd_native.clk, self.cd_sys.clk)

        num_adv = num_adv + 1
        num_clk = 0

        self.submodules.pll_idelay = pll_idelay = S7MMCM(speedgrade=platform.speedgrade)
        #pll_idelay.register_clkin(clk48, 48e6)
        pll_idelay.register_clkin(self.clk48_bufg, 48e6)
        pll_idelay.create_clkout(self.cd_idelay, 200e6, margin = 0)
        platform.add_platform_command("create_generated_clock -name idelayclk [get_pins {{{{MMCME2_ADV_{}/CLKOUT{}}}}}]".format(num_adv, num_clk))
        num_clk = num_clk + 1
        self.comb += pll_idelay.reset.eq(~rst_cpu_n) # | ~por_done
        self.submodules.idelayctrl = S7IDELAYCTRL(self.cd_idelay)
        num_adv = num_adv + 1
        num_clk = 0

        self.locked = locked = Signal()
        
        if (goblin):
            self.submodules.video_pll = video_pll = S7MMCM(speedgrade=platform.speedgrade)
            video_pll.register_clkin(self.clk48_bufg, 48e6)

            video_pll.create_clkout(self.cd_hdmi,   pix_clk, margin = 0.005)
            video_pll.create_clkout(self.cd_hdmi5x, 5*pix_clk, margin = 0.005)
            platform.add_platform_command("create_generated_clock -name hdmi_clk [get_pins {{{{MMCME2_ADV_{}/CLKOUT{}}}}}]".format(num_adv, num_clk))
            num_clk = num_clk + 1
            platform.add_platform_command("create_generated_clock -name hdmi5x_clk [get_pins {{{{MMCME2_ADV_{}/CLKOUT{}}}}}]".format(num_adv, num_clk))
            num_clk = num_clk + 1
            video_pll.expose_drp()
                
            self.comb += video_pll.reset.eq(~rst_cpu_n)
            #platform.add_false_path_constraints(self.cd_sys.clk, self.cd_vga.clk)
            platform.add_false_path_constraints(self.cd_sys.clk, video_pll.clkin)
            num_adv = num_adv + 1
            num_clk = 0

            self.comb += [ locked.eq(video_pll.locked & pll_idelay.locked & pll.locked) ]

            #video_pll.expose_drp()
        else:
            self.comb += [ locked.eq(pll_idelay.locked & pll.locked) ]
            
            
        
class QuadraFPGA(MacPeriphSoC):
    def __init__(self, variant, version, sys_clk_freq, config_flash, goblin, goblin_res, use_goblin_alt, sdcard=False, **kwargs):
        print(f"Building QuadraFPGA for board version {version}")
    
        self.platform = platform = ztex213_pds040.Platform(variant = variant, version = version)
        if (sdcard):
            platform.add_extension(ztex213_pds040._pds040_sdcard_v1_0)

        hdmi = True
        
        MacPeriphSoC.__init__(self,
                              platform=platform,
                              sys_clk_freq=sys_clk_freq,
                              csr_paging=0x800, #  default is 0x800
                              bus_interconnect = "crossbar",
                              goblin = goblin,
                              hdmi = hdmi,
                              goblin_res = goblin_res,
                              use_goblin_alt = use_goblin_alt,
                              **kwargs)
        
        self.mem_map.update(self.wb_mem_map)
        self.submodules.crg = _CRG(platform=platform, version=version, sys_clk_freq=sys_clk_freq, goblin=goblin, pix_clk=litex.soc.cores.video.video_timings[goblin_res]["pix_clk"])

        ## add our custom timings after the clocks have been defined
        xdc_timings_filename = "quadra_fpga_pds040_timings.xdc"

        if (xdc_timings_filename != None):
            xdc_timings_file = open(xdc_timings_filename)
            
            xdc_timings_lines = xdc_timings_file.readlines()
            for line in xdc_timings_lines:
                if (line[0:3] == "set"):
                    fix_line = line.strip().replace("{", "{{").replace("}", "}}")
                    #print(fix_line)
                    platform.add_platform_command(fix_line)

        MacPeriphSoC.mac_add_declrom(self, version = version, flash = False, config_flash = config_flash)
        
        # CSR locations are only allocated at finalize (first free slot), so other
        # CSR modules (e.g. --sdcard's sdblock2mem/sdcore/...) would push the SDRAM ones
        # around: pin them where they always were.
        sdram_dfii_base = 0xf0a02800
        ddrphy_base = 0xf0a01800
        self.csr.add("ddrphy", n=(ddrphy_base - self.mem_map["csr"]) // self.csr.paging)
        self.csr.add("sdram", n=(sdram_dfii_base - self.mem_map["csr"]) // self.csr.paging)
        MacPeriphSoC.mac_add_sdram(self,
                                   hwinit = False,
                                   sdram_dfii_base = sdram_dfii_base,
                                   ddrphy_base = ddrphy_base,
                                   version = version) # FIXME: can we get the appropriate value here ??? or are they only available after finalize ???
        
        if (goblin):
            MacPeriphSoC.mac_add_goblin_prelim(self)
    
        # don't enable anything on the NuBus side for XX seconds after power up
        # this avoids FPGA initialization messing with the cold boot process
        # requires us to reset the Macintosh afterward so the FPGA board
        # is properly identified
        # This is in the 'native' ClockDomain that is never reset
        # not needed, FPGA initializes fast enough, works on cold boots
        #hold_reset_ctr = Signal(30, reset=960000000)
        hold_reset_ctr = Signal(3, reset=7)
        #hold_reset_ctr = Signal(30, reset=96000000) #two seconds
        self.sync.native += If((hold_reset_ctr>0), hold_reset_ctr.eq(hold_reset_ctr - 1))
        ###good_to_go = Signal()
        ###self.comb += [ good_to_go.eq((hold_reset_ctr == 0) & self.crg.locked & self.sdram_init.done) ]
        hold_reset = Signal()
        self.comb += [ hold_reset.eq(~(hold_reset_ctr == 0) | ~self.crg.locked) ]# | ~self.sdram_init.done) ]
        ## halt_n = platform.request("halt_3v3_n")
        ## self.comb += [ halt_n.eq(~hold_reset) ] # release the 68030 only when everything's fine
        #self.comb += [ halt_n.eq(1) ] # release the 68030 only when everything's fine

        #led = platform.request("led0") # pmod56- / irq2, external led for now
        #self.comb += [ led.eq(halt_n) ]
        
        #pad_nubus_oe = platform.request("nubus_oe")
        #self.comb += pad_nubus_oe.eq(hold_reset)
        #pad_user_led_0 = platform.request("user_led", 0)
        #self.comb += pad_user_led_0.eq(~hold_reset)

        # Interface PDS040 to wishbone
        # we need to cross clock domains
        
        irq_line = self.platform.request("nmrq6_3v3_n") # active low
        fb_irq = Signal(reset = 1) # active low
        audio_irq = Signal(reset = 1) # active low
        self.comb += irq_line.eq(fb_irq & audio_irq) # active low, enable if one is lows
            
        # all accesses (reads and writes, single and line) go in order through the
        # request/data FIFOs of the bridge (which do the CDC) to this sys-domain master
        # and to a sys-domain 128-bit DRAM port (lines)
        wishbone_master_sys = wishbone.Interface(data_width=self.bus.data_width)
        self.bus.add_master(name="PDS040BridgeToWishbone", master=wishbone_master_sys)

        if (False):
            wb_forziscreen = wishbone.Interface(data_width=self.bus.data_width)
            from VintageBusFPGA_Common.Ziscreen import Ziscreen
            self.submodules.ziscreen_fifo = ClockDomainsRenamer({"read": "sys", "write": "cpu"})(AsyncFIFOBuffered(width=32, depth=1024))
            self.submodules.ziscreen = Ziscreen(platform=platform, wb=wb_forziscreen, fifo=self.ziscreen_fifo)
            self.bus.add_master(name="instscreentrace", master=wb_forziscreen)
        else:    
            self.ziscreen_fifo = None
        
        print(f"Adding the PDS040 bridge")
        import mc68040_fsm
        self.submodules.mc68040busbridge = mc68040_fsm.MC68040_FSM(soc=self,
                                                                        wb=wishbone_master_sys,
                                                                        dram_native=self.sdram.crossbar.get_port(mode="both", data_width=128, clock_domain="sys", convert_in_sys=True),
                                                                        cd_cpu="cpu",
                                                                        trace_inst_fifo=self.ziscreen_fifo,
                                                                        use_leds=not sdcard) # the busy LED is on the PMod
        if (goblin):
            MacPeriphSoC.mac_add_goblin(self, use_goblin_alt = use_goblin_alt, hdmi = hdmi, goblin_res = goblin_res, goblin_irq = fb_irq, audio_irq = audio_irq)

        if (sdcard): # Digilent PmodMicroSD on J3, same controller as the NuBusFPGA's on-board slot
            self.add_sdcard()
            # dedicated staging buffer for the SD DMAs
            # (DeclROM: SDCARD_BUF_OFFSET/SDCARD_BUF_DMA_ADDR/SDCARD_BUF_SIZE in NuBusFPGASDCardDrvr.h)
            self.add_ram("sd_buf", origin=self.mem_map["sd_buf"], size=2**14, mode="rw")

        if (False):
            wb_forzscreen = wishbone.Interface(data_width=self.bus.data_width)
            from VintageBusFPGA_Common.Zscreen import Zscreen
            self.submodules.zscreen = Zscreen(platform=platform, wb=wb_forzscreen)
            self.bus.add_master(name="screentrace", master=wb_forzscreen)
            
        
def main():
    parser = argparse.ArgumentParser(description="QuadraFPGA")
    parser.add_argument("--build", action="store_true", help="Build bitstream")
    parser.add_argument("--variant", default="ztex2.13a", help="ZTex board variant (default ztex2.13a)")
    parser.add_argument("--version", default="V1.0", help="QuadraFPGA board version (default V1.0)")
    parser.add_argument("--sys-clk-freq", default=100e6, help="QuadraFPGA system clock (default 100e6 = 100 MHz)")
    parser.add_argument("--config-flash", action="store_true", help="Configure the ROM to the internal Flash used for FPGA config")
    parser.add_argument("--goblin", action="store_true", help="add a goblin framebuffer")
    parser.add_argument("--goblin-res", default="1920x1080@60Hz", help="Specify the goblin resolution")
    parser.add_argument("--goblin-alt", action="store_true", help="Use alternate HDMI Phy with Audio support (requires Full HD resolution)")
    parser.add_argument("--sdcard", action="store_true", help="PMod (J3): Digilent PmodMicroSD, with the DeclROM's SD card driver (replaces the busy LED)")
    builder_args(parser)
    vivado_build_args(parser)
    args = parser.parse_args()

    if (args.goblin_alt and (args.goblin_res != "1920x1080@60Hz")):
        print(" ***** ERROR ***** : Goblin Alt PHY currently only supports Full HD\n");
        assert(False)

    if (True):
        f = open("decl_rom_config.mak","w+")
        hres = int(args.goblin_res.split("@")[0].split("x")[0])
        vres = int(args.goblin_res.split("@")[0].split("x")[1])
        f.write("TARGET=QUADRAFPGA\n")
        f.write("FEATURES+= -DQUADRAFPGA")
        # f.write(" -DENABLE_RAMDSK") # only NuBusFPGA for now
        if (args.sdcard):
            f.write(" -DENABLE_SDCARD")
        if (args.goblin_alt):
            f.write(" -DENABLE_HDMIAUDIO") # no audio in litex-style not-hdmi phy
        else:
            f.write(" -DENABLE_HDMI_ALT_CHANGE");
            if (args.version == "V1.0"):
                f.write(" -DENABLE_HDMI_ALT_CHANGE_48MHZ");
                
        f.write("\n");
        f.write(f"HRES={hres}\n");
        f.write(f"VRES={vres}\n");
        f.close()

    if (True):
        f = open("board.inc", "w+")
        f.write(f"            .string        \"QuadraFPGA {args.version}\\0\"        /*  revision level */")
        f.close()
    
    soc = QuadraFPGA(**soc_core_argdict(args),
                     variant=args.variant,
                     version=args.version,
                     sys_clk_freq=int(float(args.sys_clk_freq)),
                     config_flash=args.config_flash,
                     goblin=args.goblin,
                     goblin_res=args.goblin_res,
                     use_goblin_alt=args.goblin_alt,
                     sdcard=args.sdcard)

    version_for_filename = args.version.replace(".", "_")

    soc.platform.name += "_" + version_for_filename
    
    builder = Builder(soc, **builder_argdict(args))
    builder.build(**vivado_build_argdict(args), run=args.build)

    # Generate modified CSR registers definitions/access functions to netbsd_csr.h.
    # should be split per-device (and without base) to still work if we have identical devices in different configurations on multiple boards
    # now it is split

    csr_contents_dict = nubus_to_fpga_export.get_csr_header_split(
        regions   = soc.csr_regions,
        constants = soc.constants,
        csr_base  = soc.mem_regions['csr'].origin)
    for name in csr_contents_dict.keys():
        write_to_file(os.path.join("quadrafpga_csr_{}.h".format(name)), csr_contents_dict[name])
    
if __name__ == "__main__":
    main()
