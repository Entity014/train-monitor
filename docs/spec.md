# train-monitor: spec (ร่าง 2027-01-01)

## เป้าหมาย

เปิดหน้าเว็บหน้าเดียวแล้วรู้ว่างาน `project_a`, `project_b`, `project_c` และ project ที่จะมีในอนาคต กำลังรันที่เครื่องไหน รันมานานเท่าไร และถึงไหนแล้ว ใช้ได้จากมือถือผ่าน Tailscale เท่านั้น

**ถือว่าสำเร็จเมื่อ**

- งานที่รันอยู่ขึ้นบนหน้าเว็บภายใน 60 วินาที และงานที่จบแล้วเปลี่ยนเป็น "ไม่ได้รัน"
- ปิด laptop แล้วหน้าเว็บยังเปิดได้ และแสดงค่าล่าสุดของ laptop พร้อมเวลาที่เห็นครั้งสุดท้าย
- ไม่ต้องแก้ code ของทั้ง 3 งาน
- project ใหม่ใต้ `projects` ที่รัน Python ขึ้นบนหน้าเว็บเอง โดยไม่ต้องแก้ไฟล์ตั้งค่า

## ส่วนประกอบ

| ส่วน | รันที่ | หน้าที่ |
|---|---|---|
| `agent.py` | laptop, `pc`, Ally | ตอบ `GET /status` เป็น JSON อ่านอย่างเดียว |
| `dashboard.py` | `pc` | ดึง `/status` จากทุกเครื่องทุก 30 วินาที เก็บค่าล่าสุดลง `state.json` และเสิร์ฟหน้าเว็บ |

ใช้ Python 3.12 และ standard library เท่านั้น หน้าเว็บเป็น HTML ที่สร้างจาก server และ refresh เองทุก 30 วินาที

## เส้นทางข้อมูล

| จาก `pc` ไป | ที่อยู่ |
|---|---|
| laptop | `LAPTOP_TAILSCALE_IP:8765` (Tailscale) |
| Ally | `ALLY_LAN_IP:8765` (LAN) |
| `pc` เอง | `127.0.0.1:8765` |

หน้าเว็บอยู่ที่ `http://PC_TAILSCALE_IP:8080`

## ข้อมูลที่ agent ส่ง

- เครื่อง: CPU load, RAM, GPU (ใช้ `nvidia-smi` ถ้ามี)
- ต่องาน: รันอยู่หรือไม่, รันมานานเท่าไร, 10 บรรทัดท้ายของ log ล่าสุด, เวลาที่ log ถูกเขียนครั้งสุดท้าย, ความคืบหน้าถ้าอ่านได้

## การหางาน

agent หา process ของ Python ที่เกี่ยวกับ folder ใต้ `root` เอง แล้วใช้ชื่อ folder เป็นชื่อ project (Linux ดูจาก working directory และ command line, Windows ดูจาก command line) process ของ editor และ tool เช่น language server ถูกข้ามตามรายการ `ignore`

## ไฟล์ตั้งค่า (เครื่องละไฟล์)

```json
{
  "root": "/home/USER/projects",
  "ignore": ["language_server", "lsp", "ruff"],
  "projects": {
    "project_a": {
      "log": "perception/runs/*/run.log",
      "progress": "seed \\d+ done",
      "total": 5
    }
  }
}
```

`projects` ไม่บังคับ ใช้เพิ่มรายละเอียดให้ project ที่ต้องการ

- `log`: glob นับจาก folder ของ project ระบบใช้ไฟล์ที่ใหม่สุด ถ้าไม่ตั้ง จะหา `*.log` ที่ถูกเขียนล่าสุดใน project
- `progress`, `total`: ถ้าไม่มี หน้าเว็บแสดงเฉพาะ log

**ข้อจำกัด:** บน Ally (Windows) จะเจอเฉพาะ process ที่ command line มี path ของ project งานที่ส่งจาก laptop ไปรันบน Ally ต้องเพิ่มรายการใน `projects` พร้อมข้อความ `process` ที่ใช้จับ

## กรณีผิดพลาด

- เครื่องไม่ตอบใน 5 วินาที: ขึ้น offline และแสดงค่าล่าสุดพร้อมเวลา
- ไม่พบ log หรืออ่านไม่ได้: การ์ดของงานนั้นบอกสาเหตุ งานอื่นแสดงตามปกติ
- ไม่มี `nvidia-smi` (laptop, Ally): ไม่แสดงช่อง GPU

## ความปลอดภัย

- หน้าเว็บ bind ที่ Tailscale IP ของ `pc` เท่านั้น ไม่มี login ใครที่อยู่ใน tailnet เปิดดูได้
- agent อ่านเฉพาะ log ใต้ `root` ไม่รับคำสั่ง และไม่รับ path จาก request
- แต่ละตัว bind เฉพาะ IP ที่ต้องใช้ (agent ของ laptop bind ที่ Tailscale IP) ส่วน Ally ใช้ firewall รับเฉพาะ `PC_LAN_IP`
- ไม่เปิด port ออก internet

## ติดตั้ง

- Linux: systemd user service (`pc` ต้องเปิด `loginctl enable-linger` เพื่อให้รันหลัง reboot โดยไม่ต้อง login)
- Ally: Task Scheduler รันตอน login และเพิ่ม firewall rule สำหรับ port 8765

## ทดสอบ

- `agent.py --check`: ทดสอบการอ่าน log และความคืบหน้าด้วยไฟล์จำลอง
- รันจริง: เปิดงานสั้น ๆ แล้วดูว่าหน้าเว็บเปลี่ยนจากรันเป็นจบ และปิด agent ของ laptop แล้วดูว่าขึ้น offline

- เปิดจากมือถือที่ต่อ Tailscale ได้ และเปิดไม่ได้เมื่อปิด Tailscale
- เปิดงานใน folder ใหม่ใต้ `root` แล้วดูว่าขึ้นเอง

## ไม่ทำในรอบแรก

กราฟ loss, การแจ้งเตือน, ปุ่มสั่งหยุดหรือเริ่มงาน, อ่าน TensorBoard

## ยังไม่รู้ (จะตรวจตอนลงมือ)

- `project_c` เขียน output ของการเทรนลงไฟล์หรือไม่ ถ้าแสดงแค่บน terminal จะอ่านความคืบหน้าไม่ได้ ทางเลือกคือเก็บ output ด้วย `tee` ตอนสั่งรัน หรืออ่านจาก TensorBoard ในรอบหลัง
- `project_b` เขียน log ไว้ที่ไหน
- IP ของ Ally บน LAN อาจเปลี่ยน (DHCP)
