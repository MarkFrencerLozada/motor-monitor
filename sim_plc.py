"""Fake PLC for testing Motor Monitor over Modbus TCP.

Run:  python sim_plc.py
Serves holding registers on 127.0.0.1:5020, unit/slave id 1:
  HR0 = motor current   (A x 100)
  HR1 = winding temp    (deg C x 10)
  HR2 = vibration       (mm/s RMS x 100)
Cycle: 60 s normal, 60 s developing fault (heating + rising vibration), 60 s recovery.
Press Ctrl+C to stop.
"""
import asyncio, random, time

from pymodbus.server import ModbusTcpServer
from pymodbus.simulator import DataType, SimData, SimDevice

HOST, PORT = "127.0.0.1", 5020
FLA = 55.0      # match the FLA in the dashboard nameplate panel
SAMPLE = 2.0    # seconds between process updates
CYCLE = 180     # seconds: 0-60 normal, 60-120 fault, 120-180 recovery

REGS = [0, 0, 0]  # current x100, temp x10, vib x100 (updated by plant())


async def on_access(function_code, start_address, address, count,
                    current_registers, set_values):
    """Called on every read/write: refresh the registers with the live values."""
    for i in range(count):
        idx = address + i - start_address
        if 0 <= address + i < len(REGS) and 0 <= idx < len(current_registers):
            current_registers[idx] = REGS[address + i]
    return None


device = SimDevice(
    id=1,
    simdata=[SimData(0, count=10, values=0, datatype=DataType.REGISTERS)],
    action=on_access,
)


async def plant():
    temp, t0, n = 72.0, time.time(), 0
    while True:
        phase = (time.time() - t0) % CYCLE
        fault = 60 <= phase < 120
        n = n + 1 if fault else 0
        if fault:
            temp += 0.8 + random.uniform(-0.2, 0.2)
        else:
            temp += (72 - temp) * 0.08 + random.uniform(-0.3, 0.3)
        cur = FLA * 0.8 + 0.005 * FLA * n + random.uniform(-0.4, 0.4) * FLA / 20
        vib = 2.0 + 0.05 * n + random.uniform(-0.2, 0.2)
        REGS[0], REGS[1], REGS[2] = int(cur * 100), int(temp * 10), int(max(vib, 0) * 100)
        print("%s  %-6s I=%.2f A  T=%.1f C  V=%.2f mm/s"
              % (time.strftime("%H:%M:%S"), "FAULT" if fault else "normal",
                 REGS[0] / 100, REGS[1] / 10, REGS[2] / 100))
        await asyncio.sleep(SAMPLE)


async def main():
    server = ModbusTcpServer(device, address=(HOST, PORT))
    print("Fake PLC on %s:%d  (unit 1, holding registers 0-2). Ctrl+C to stop." % (HOST, PORT))
    await asyncio.gather(server.serve_forever(), plant())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped.")
