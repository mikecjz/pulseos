"""Single-slice Cartesian spin echo, with optional inversion recovery."""

import math

import pypulseq as pp

from pulseos_seq import param

SEQUENCE = "se2d"

PARAMS = {
    "FOV": param(0.256, "m", "In-plane field of view", min=0.1, max=0.6),
    "N": param(64, "", "Even matrix size along both axes", min=8, max=256, integer=True),
    "slice_thickness": param(3e-3, "m", "Excited slice thickness", min=2e-3, max=20e-3),
    "TR": param(0.5, "s", "Time between excitations", min=1e-3, max=20),
    "TE": param(12e-3, "s", "Excitation centre to spin echo", min=1e-3, max=0.5),
    "TI": param(0, "s", "Inversion centre to excitation centre (0 disables inversion)", min=0, max=10),
}


def build(b, p):
    if p.N % 2:
        raise ValueError("N must be even")
    system = b.system

    def interval(name, seconds, minimum):
        raster = system.block_duration_raster
        ticks = round(seconds / raster)
        if abs(ticks * raster - seconds) > 1e-9:
            raise ValueError(f"{name} does not align with the {raster * 1e6:g} us block raster")
        if seconds < minimum - 1e-9:
            raise ValueError(f"{name} is too short (minimum {minimum * 1e3:g} ms)")
        return ticks * raster

    # Select the slice at excitation. The two 180-degree pulses are non-selective.
    rf, gz, rephase = pp.make_sinc_pulse(
        flip_angle=math.pi / 2, duration=2e-3, slice_thickness=p.slice_thickness,
        apodization=0.5, time_bw_product=4, system=system, return_gz=True,
        delay=system.rf_dead_time, use="excitation",
    )
    refocus = pp.make_block_pulse(math.pi, phase_offset=math.pi / 2, duration=1e-3,
                                  delay=system.rf_dead_time, use="refocusing", system=system)
    if p.TI:
        inversion = pp.make_block_pulse(math.pi, duration=1e-3, delay=system.rf_dead_time,
                                        use="inversion", system=system)
    dk = 1 / p.FOV
    gx = pp.make_trapezoid("x", flat_area=p.N * dk, flat_time=p.N * 40e-6, system=system)
    adc = pp.make_adc(p.N, duration=gx.flat_time, delay=gx.rise_time, system=system)
    gx_pre = pp.make_trapezoid("x", area=-gx.area / 2, system=system)
    gy_max = pp.make_trapezoid("y", area=p.N * dk / 2, system=system)
    spoil = pp.make_trapezoid("x", area=2 * p.N * dk, system=system)

    # Pad gradient blocks to put the refocusing centre exactly halfway to the ADC centre.
    exc = rf.delay + pp.calc_rf_center(rf)[0]
    ref = refocus.delay + pp.calc_rf_center(refocus)[0]
    echo = adc.delay + gx.flat_time / 2
    first = pp.calc_duration(rf, gz) - exc + ref
    second = pp.calc_duration(refocus) - ref + echo
    half = interval("TE/2", p.TE / 2, max(first + pp.calc_duration(rephase),
                                          second + pp.calc_duration(gx_pre, gy_max)))
    prep = 0
    if p.TI:
        inv = inversion.delay + pp.calc_rf_center(inversion)[0]
        prep = interval("TI", p.TI, pp.calc_duration(inversion) - inv + exc) + inv - exc
    active = prep + exc + 2 * half - echo + pp.calc_duration(gx, adc)
    tr = interval("TR", p.TR, active + pp.calc_duration(spoil))

    for line in b.loop("line", range(p.N)):
        start = b.now()
        if p.TI:
            b.block("inversion", rf=inversion, delay=pp.make_delay(prep))
        centre = b.now() + exc
        b.block("excitation", rf=rf, gz=gz)
        b.block("rephase", gz=rephase, delay=pp.make_delay(half - first))
        b.block("refocusing", rf=refocus)
        gy = pp.make_trapezoid("y", area=(line - p.N // 2) * dk, duration=pp.calc_duration(gy_max), system=system)
        b.block("prephase", gx=gx_pre, gy=gy, delay=pp.make_delay(half - second))
        readout = b.now()
        b.block("readout", gx=gx, adc=adc)
        b.block("spoil", gx=spoil, delay=pp.make_delay(tr - active))
        if line == 0:
            if p.TI:
                b.mark("TI", centre, start=start + inv)
            b.mark("TE", readout + echo, start=centre)
            b.mark("TR", b.now(), start=start)
