![Desktop view](screenshot-desktop.png)

![Nameplate panel](screenshot-nameplate.png)

![Modbus input](screenshot-modbus.png)

<img src="screenshot-phone.png" width="300" alt="Phone view">

# Motor Monitor Dashboard

A lightweight Flask web dashboard for industrial motor condition monitoring. It tracks current, winding temperature, and vibration, flags OK / WARN / ALARM status, and estimates minutes to a temperature alarm from the recent trend.

Built by a licensed Electrical Engineer (REE) and marine Electro-Technical Officer. It runs on a phone or tablet under Termux.



![Dashboard](docs/screenshot.png)



## Features

- Live charts: current (A), temperature (C), vibration (mm/s)
- Per-sensor and overall OK / WARN / ALARM status
- Linear-trend estimate of minutes until temperature alarm
- Built-in fault simulator (Inject fault button) for demos
- REST endpoint for feeding real sensor readings

## Run

    pip install -r requirements.txt
    python3 app.py

Open http://localhost:5070

## API

- GET /api/data : latest reading, status, trend, last 60 samples
- POST /api/reading : submit a reading
- POST /api/fault : toggle the simulated fault

Example:

    curl -X POST localhost:5070/api/reading -H "Content-Type: application/json" -d '{"current":18.5,"temp":85,"vib":2.1}'

## Alarm limits

Limits are computed from the motor nameplate (editable in the UI):

| Signal | Warn | Alarm | Basis |
|---|---|---|---|
| Winding temperature | 40 C + rated rise (B 120, F 145, H 165 C) | Thermal class limit (B 130, F 155, H 180 C) | IEC 60034-1 / IEC 60085 |
| Vibration (RMS velocity) | Zone B/C boundary | Zone C/D boundary | ISO 20816-3, by machine group and foundation |
| Current | FLA x service factor | +10% | Engineering choice, not from a standard |

Assumes a winding temperature sensor. Motors under 15 kW are outside the scope of ISO 20816-3.

## Modbus TCP input

Reads current, winding temperature and vibration from holding registers (function 03, unsigned 16-bit, value = register x scale). Host, port, unit ID, register addresses and scales are set in the UI. If the connection is lost, the built-in simulator takes over until it returns. `sim_plc.py` is a fake PLC for testing without hardware.

## Roadmap

- [x] Nameplate-based thresholds with cited standards
- [ ] CSV import / export
- [x] Modbus input (pymodbus)

## Author

Mark Frencer Lozada, REE | github.com/MarkFrencerLozada




