# PresenDex database and QR-code plan

## Database in the current prototype

The app creates these tables in a local SQLite database. New tables are created automatically when the app starts:

| Table | Stores |
| --- | --- |
| `accounts` | Admin and teacher usernames, names, Argon2 password hashes, roles, and first-login password-change state |
| `classes` | Class names and the assigned class teacher |
| `students` | Student names, random internal student codes, class membership, and active status |
| `attendance_records` | One daily status per student, who marked it, and when it was last changed |
| `attendance_schedules` | School-wide or class-specific default, weekday, and date-specific start times |

Foreign keys connect the tables. A unique rule allows only one attendance record per student per day. Student records are deactivated instead of erased, so older attendance reports can still refer to them.

The first admin account is created once from the local computer. Teachers get accounts from the admin and must change the temporary password when they first sign in. Passwords are hashed with Argon2; the database never stores the original password. Teacher permissions are checked by the API for every class, student, attendance, and CSV request.

The local database is useful while one computer runs the service. It must stay out of GitHub; the public repository is for source files only. Do not use real student information in this local prototype.

## Moving to a shared school database

When the school laptop and other devices need to read and update the same records, the intended shape is:

```text
Teacher browser ─┐
                 ├─ HTTPS ─> PresenDex API ─> PostgreSQL database
ESP32 terminal ─┘
```

The web page and ESP32 should talk to the API, never directly to the database. The API stays on an always-on server, so records remain available when the school laptop is off. PostgreSQL is a client/server database; its server accepts application connections. SQLite is an embedded local file and its guidance recommends a client/server database when many computers need direct network access to the same database. [PostgreSQL connection model](https://www.postgresql.org/docs/current/connect-estab.html) · [SQLite usage guidance](https://www.sqlite.org/whentouse.html)

SQLAlchemy is already used to describe the schema and connect to SQLite or PostgreSQL. Before moving real records to a hosted database, add Alembic migrations, test a backup-and-restore process, keep the connection secret outside GitHub, require HTTPS, add account recovery and sign-in rate limits, and agree with school staff about who can access records and how long to retain them.


## Attendance overview and school start times

The class workspace shows each active student's attendance rate and counts for present, late, absent, and excused records. The rate is present plus late divided by days with a recorded status; days with no saved attendance are not included. The marked-days selector lists dates with at least one attendance record so a teacher or admin can jump to them.

Admins can set a general school start time, weekday rules from Monday to Friday, and one-off date rules. They can also set class-specific rules. Teachers can create and remove rules only for classes assigned to them. When rules overlap, date-specific rules win over weekday rules, which win over the general default; a class-specific rule wins over a school-wide rule at the same level. Times use the computer's local clock, so set the school computer's time zone correctly.

The protected check-in API marks a new scan as present through the configured start time and late after it. If the student already has an attendance record for that day, a repeat scan returns the saved status without changing it. Teachers scan student QR codes with a webcam connected to the laptop. The ESP32 connects to the same laptop by USB serial; the browser sends the check-in result to the ESP32 after the API responds.

## QR-code approach

Active students can now have a PNG QR image generated from their random student code. An admin or the teacher assigned to that student's class can download it from the student list. The image contains only the code, not the student's name. Browser webcam scanning is implemented. The dashboard decodes the QR locally with the bundled jsQR library, then sends only the student code to the check-in API. The camera image is not uploaded or saved.

A teacher signs in, chooses their class, and starts the webcam scanner in the dashboard. The browser requests camera permission and decodes the QR locally. It sends only the decoded code to the API, which checks class access and records attendance once for that day. The camera needs a secure browser context: use `localhost` on the laptop or an HTTPS site. For the local prototype, the ESP32 is connected to that laptop by USB serial using the browser's Web Serial feature. It shows `Scan QR Code` while idle, `Already Marked` for a repeat scan, and the student's name with the recorded result after a new check-in. It beeps once for a new check-in and five times for an invalid QR or check-in error. The ESP32 does not read the camera or decide attendance; the signed-in API does those jobs.

Direct ESP32 Wi-Fi communication is a future task for when the terminal must work without a USB cable. The ESP32 must not connect directly to the database. A student QR code identifies a student; it does not authorize attendance changes.

A printed QR code can be copied, so it should be treated as an identifier rather than proof of identity. For the school demo, a teacher should visually confirm the student. We should not use face recognition for this project.
