#include <Wire.h>
#include <LiquidCrystal_I2C.h>

constexpr int SDA_PIN = 21;
constexpr int SCL_PIN = 22;
constexpr int BUZZER_PIN = 26;
// The reported behavior matches a low-level-trigger buzzer module.
constexpr uint8_t BUZZER_ON = LOW;
constexpr uint8_t BUZZER_OFF = HIGH;
constexpr unsigned long MESSAGE_MS = 6000;

LiquidCrystal_I2C lcd(0x27, 16, 2);
String incomingLine;
unsigned long messageExpiresAt = 0;
bool showingMessage = false;

void showHome() {
  lcd.clear();
  lcd.setCursor(0, 0);
  lcd.print("Scan QR Code");
  lcd.setCursor(0, 1);
  lcd.print("                ");
  showingMessage = false;
}

void beepOnce() {
  digitalWrite(BUZZER_PIN, BUZZER_ON);
  delay(160);
  digitalWrite(BUZZER_PIN, BUZZER_OFF);
}

void beepError() {
  for (int i = 0; i < 5; i++) {
    digitalWrite(BUZZER_PIN, BUZZER_ON);
    delay(100);
    digitalWrite(BUZZER_PIN, BUZZER_OFF);
    if (i < 4) delay(120);
  }
}

void showError(String message) {
  lcd.clear();
  lcd.setCursor(0, 0);
  lcd.print(message.substring(0, 16));
  lcd.setCursor(0, 1);
  if (message.length() > 16) {
    lcd.print(message.substring(16, 32));
  }
  beepError();
  showingMessage = true;
  messageExpiresAt = millis() + MESSAGE_MS;
}

void handleCommand(String line) {
  line.trim();
  if (line == "HOME") {
    showHome();
    return;
  }
  if (line == "DUP") {
    lcd.clear();
    lcd.setCursor(0, 0);
    lcd.print("Already Marked");
    showingMessage = true;
    messageExpiresAt = millis() + MESSAGE_MS;
    return;
  }

  int separator = line.indexOf('|');
  String command = separator >= 0 ? line.substring(0, separator) : line;
  String message = separator >= 0 ? line.substring(separator + 1) : "";

  if (command == "PRESENT" || command == "LATE") {
    lcd.clear();
    lcd.setCursor(0, 0);
    lcd.print(message.substring(0, 16));
    lcd.setCursor(0, 1);
    lcd.print(command == "LATE" ? "Marked Late" : "Marked Present");
    beepOnce();
    showingMessage = true;
    messageExpiresAt = millis() + MESSAGE_MS;
    return;
  }
  if (command == "ERROR") {
    showError(message.length() ? message : "Check-in error");
    return;
  }
}

void setup() {
  digitalWrite(BUZZER_PIN, BUZZER_OFF);
  pinMode(BUZZER_PIN, OUTPUT);
  digitalWrite(BUZZER_PIN, BUZZER_OFF);

  Wire.begin(SDA_PIN, SCL_PIN);
  lcd.init();
  lcd.backlight();
  showHome();

  Serial.begin(115200);
  Serial.setTimeout(25);
}

void loop() {
  while (Serial.available()) {
    char character = static_cast<char>(Serial.read());
    if (character == '\n') {
      handleCommand(incomingLine);
      incomingLine = "";
    } else if (character != '\r' && incomingLine.length() < 96) {
      incomingLine += character;
    }
  }

  if (showingMessage && static_cast<long>(millis() - messageExpiresAt) >= 0) {
    showHome();
  }
}
