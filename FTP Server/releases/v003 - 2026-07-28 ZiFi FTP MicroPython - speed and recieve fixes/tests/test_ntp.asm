; Тест NTP: настроить Wi-Fi передачей zifi.ini целиком, затем запросить время.
;
; Z80 сам ничего в INI не разбирает — отдаёт байты как есть командой WIFI_INI
; (0x03), а SSID/пароль/смещение достаёт ESP. Поле time: — смещение от GMT,
; его применяет main.py в обработчике NTP.
;
; Формат ini дословно как в настоящем zifi.ini репозитория ZiFi:
;     SSID: имя
;     password: пароль
;     time: +2

    device zxspectrum48
    org 0x8000

SYNC        equ 0x5A
CMD_ECHO    equ 0x00
CMD_WIFIINI equ 0x03
CMD_PING    equ 0x04
CMD_NTP     equ 0x22
RESP_WIFI   equ 0x83
RESP_NTP    equ 0xA2
RESP_READY  equ 0xF0
RESP_ACK    equ 0xFE
RESP_ERROR  equ 0xEE

ZIFI_CR     equ 0xC7EF          ; управление очередями и версия API
ZIFI_DR     equ 0xBFEF          ; байт данных RX/TX
ZIFI_RXCNT  equ 0xC0EF          ; сколько байт принято
ZIFI_TXFREE equ 0xC1EF          ; сколько места в очереди передачи

Start:
    ld a, 2
    call 0x1601

    ld hl, msg_start
    call PrintString

    ; Инициализация ZiFi обязательна: без режима API 1 очереди мертвы,
    ; ZIFI_RXCNT всегда 0, и любое чтение зависает навсегда.
    call InitZiFi

    ; Готовность ESP: шлём PING, пока не ответит READY.
    call WaitReady
    ld hl, msg_ready
    call PrintString

    ; --- Передаём zifi.ini целиком ---
    ld hl, msg_sending
    call PrintString
    ld hl, ini_text
    ld bc, ini_len
    ld a, CMD_WIFIINI
    call SendPacket

    ld a, RESP_ACK
    call ReadPacket
    jr c, .no_answer
    ld hl, msg_ack
    call PrintString

    ; Подключение может занять секунды — ждём ответ дольше обычного.
    ld a, RESP_WIFI
    ld b, 40                     ; попыток по ~0.4 c
    call ReadPacketLong
    jr c, .no_answer

    ; payload: [0]=статус (1=подключено), [1..4]=IP
    ld a, (PktBuf)
    or a
    jr z, .wifi_failed

    ld hl, msg_ip
    call PrintString
    ld hl, PktBuf+1
    call PrintIp

    ; --- Запрашиваем время ---
    ld hl, msg_asking
    call PrintString
    ld hl, 0
    ld bc, 0
    ld a, CMD_NTP
    call SendPacket

    ld a, RESP_ACK
    call ReadPacket
    jr c, .no_answer

    ld a, RESP_NTP
    ld b, 40
    call ReadPacketLong
    jr c, .no_answer

    ; payload: 14 символов YYYYMMDDHHMMSS
    ld hl, msg_time
    call PrintString
    call PrintStamp
    ld hl, msg_done
    call PrintString
    jr HaltState

.wifi_failed:
    ld hl, msg_wifi_fail
    call PrintString
    jr HaltState

.no_answer:
    ld hl, msg_timeout
    call PrintString

HaltState:
    jr HaltState

; ---------------------------------------------------------------- ZiFi

; Включить режим API 1 и очистить очередь приёма. Повторяет ZiFi_Init из
; src/zifi_uart.asm. Если ZiFi не отвечает — сообщить и остановиться.
InitZiFi:
    ld bc, ZIFI_CR
    ld a, 0xF1                  ; режим API 1
    out (c), a
    ld a, 0xFF                  ; запрос версии
    out (c), a
    ld de, 0
.wait_ver:
    in a, (c)
    cp 0xFF
    jr nz, .present
    dec de
    ld a, d
    or e
    jr nz, .wait_ver
    ld hl, msg_nozifi
    call PrintString
    jr HaltState
.present:
    ld bc, ZIFI_CR
    ld a, 1                     ; очистить очередь приёма ESP->Z80
    out (c), a
    ret

; ------------------------------------------------------------- передача

; Отправить пакет: A=CMD, HL=данные, BC=длина.
; Формат [SYNC][CMD][LEN_L][LEN_H][DATA][CSUM], CSUM = XOR всего после SYNC.
SendPacket:
    ld (SendPtr), hl
    ld (SendLen), bc
    ld (SendCmd), a
    xor a
    ld (Csum), a

    ld a, SYNC
    call PutChar                ; SYNC в сумму не входит
    ld a, (SendCmd)
    call PutSum
    ld a, (SendLen)             ; LEN_L
    call PutSum
    ld a, (SendLen+1)           ; LEN_H
    call PutSum

    ld hl, (SendPtr)
    ld bc, (SendLen)
.body:
    ld a, b
    or c
    jr z, .finish
    ld a, (hl)
    push hl
    push bc
    call PutSum
    pop bc
    pop hl
    inc hl
    dec bc
    jr .body
.finish:
    ld a, (Csum)
    jp PutChar

; Отправить байт и учесть его в контрольной сумме.
PutSum:
    ld e, a
    ld a, (Csum)
    xor e
    ld (Csum), a
    ld a, e
    jp PutChar

; Блокирующая запись байта в очередь ESP.
PutChar:
    push af
.wait:
    ld bc, ZIFI_TXFREE
    in a, (c)
    or a
    jr z, .wait
    pop af
    ld bc, ZIFI_DR
    out (c), a
    ret

; --------------------------------------------------------------- приём

; Опрос готовности: PING, пока не придёт READY. ESP сам в линию ничего не
; пишет, поэтому мусора нет, а повтор закрывает время загрузки ESP.
WaitReady:
    ld hl, 0
    ld bc, 0
    ld a, CMD_PING
    call SendPacket
    ld a, RESP_READY
    call ReadPacket
    jr c, WaitReady
    ret

; Ждать пакет с командой A. Payload в PktBuf, длина в PktLen.
; CF=1 при тайм-ауте. Чужие пакеты дочитываются целиком и отбрасываются,
; поэтому поток не рассинхронизируется. Доклад об ошибке (0xEE) печатается.
ReadPacket:
    ld (WantCmd), a
.again:
    call ReadByteTO
    ret c
    cp SYNC
    jr nz, .again
    call ReadByteTO
    ret c
    ld (GotCmd), a
    call ReadByteTO             ; LEN_L
    ret c
    ld l, a
    call ReadByteTO             ; LEN_H
    ret c
    ld h, a
    ld (PktLen), hl

    ld de, PktBuf
    ld bc, (PktLen)
.body:
    ld a, b
    or c
    jr z, .csum
    push bc
    push de
    call ReadByteTO
    pop de
    pop bc
    ret c
    ; Пишем только первые PKT_MAX байт, остаток просто вычитываем.
    ld hl, PktBuf+PKT_MAX
    push hl
    or a
    sbc hl, de
    pop hl
    jr z, .skip_store
    ld (de), a
    inc de
.skip_store:
    dec bc
    jr .body
.csum:
    call ReadByteTO             ; CSUM (в тесте не проверяем)
    ret c
    ld a, (GotCmd)
    cp RESP_ERROR
    jr nz, .check
    ; Прошивка доложила об исключении — показать текст.
    ld hl, msg_esperr
    call PrintString
    call PrintPayload
    jr .again
.check:
    ld hl, WantCmd
    cp (hl)
    jr nz, .again
    or a                        ; CF=0 — успех
    ret

; Как ReadPacket, но ждёт B попыток (для долгих операций: Wi-Fi, NTP).
ReadPacketLong:
    ld (LongCmd), a
.loop:
    ld a, (LongCmd)
    push bc
    call ReadPacket
    pop bc
    ret nc
    djnz .loop
    scf
    ret

; Байт с тайм-аутом. CF=1 — не дождались.
ReadByteTO:
    ld de, 50000
.wait:
    ld bc, ZIFI_RXCNT
    in a, (c)
    or a
    jr nz, .got
    dec de
    ld a, d
    or e
    jr nz, .wait
    scf
    ret
.got:
    ld bc, ZIFI_DR
    in a, (c)
    or a                        ; CF=0
    ret

; ---------------------------------------------------------------- вывод

PrintString:
    ld a, (hl)
    or a
    ret z
    push hl
    rst 0x10
    pop hl
    inc hl
    jr PrintString

; Напечатать IP из четырёх байт по адресу HL.
PrintIp:
    ld b, 4
.loop:
    ld a, (hl)
    push hl
    push bc
    call PrintByteDec
    pop bc
    pop hl
    inc hl
    dec b
    jr z, .done
    push hl
    push bc
    ld a, '.'
    rst 0x10
    pop bc
    pop hl
    jr .loop
.done:
    ld a, 13
    rst 0x10
    ret

; Напечатать A как десятичное число без ведущих нулей.
PrintByteDec:
    ld c, 0                     ; была ли значащая цифра
    ld b, 100
    call .digit
    ld b, 10
    call .digit
    add a, '0'
    rst 0x10
    ret
.digit:
    ld d, 0
.count:
    cp b
    jr c, .ready
    sub b
    inc d
    jr .count
.ready:
    ld e, a                     ; остаток
    ld a, d
    or a
    jr nz, .show
    ld a, c
    or a
    jr z, .skip                 ; ведущий ноль не печатаем
.show:
    push de
    push bc
    ld a, d
    add a, '0'
    rst 0x10
    pop bc
    pop de
    ld c, 1
.skip:
    ld a, e
    ret

; Напечатать метку времени YYYYMMDDHHMMSS как YYYY-MM-DD HH:MM:SS.
PrintStamp:
    ld hl, PktBuf
    ld b, 4
    call PrintDigits            ; год
    ld a, '-'
    rst 0x10
    ld b, 2
    call PrintDigits            ; месяц
    ld a, '-'
    rst 0x10
    ld b, 2
    call PrintDigits            ; день
    ld a, ' '
    rst 0x10
    ld b, 2
    call PrintDigits            ; часы
    ld a, ':'
    rst 0x10
    ld b, 2
    call PrintDigits            ; минуты
    ld a, ':'
    rst 0x10
    ld b, 2
    jp PrintDigits              ; секунды

; Напечатать B символов из HL.
PrintDigits:
    ld a, (hl)
    push hl
    push bc
    rst 0x10
    pop bc
    pop hl
    inc hl
    dec b
    jr nz, PrintDigits
    ret

; Напечатать payload как текст (для доклада об ошибке).
PrintPayload:
    ld hl, (PktLen)
    ld a, h
    or l
    jr z, .done
    ld bc, (PktLen)
    ld hl, PktBuf
.loop:
    ld a, (hl)
    push hl
    push bc
    rst 0x10
    pop bc
    pop hl
    inc hl
    dec bc
    ld a, b
    or c
    jr nz, .loop
.done:
    ld a, 13
    rst 0x10
    ret

; ----------------------------------------------------------------- данные

msg_start:     db "NTP via zifi.ini", 13, 0
msg_nozifi:    db "ZiFi not found!", 13, 0
msg_ready:     db "ESP ready.", 13, 0
msg_sending:   db "Sending zifi.ini...", 13, 0
msg_ack:       db "ACK. Connecting to WiFi...", 13, 0
msg_ip:        db "IP: ", 0
msg_asking:    db "Asking NTP...", 13, 0
msg_time:      db "Time: ", 0
msg_done:      db 13, "OK", 13, 0
msg_wifi_fail: db "WiFi FAILED (check SSID/pwd)", 13, 0
msg_timeout:   db "No answer from ESP!", 13, 0
msg_esperr:    db "ESP error: ", 0

; Содержимое zifi.ini. Формат дословно как в настоящем файле: три ключа,
; без кавычек. time: — смещение от GMT в часах, знак обязателен для минуса.
; Значения намеренно вымышленные: тест проверяет РАЗБОР формата, а не связь,
; и настоящие данные сети в публичном репозитории не место.
ini_text:
    db "SSID: TestNetwork", 13, 10
    db "password: TestPassword", 13, 10
    db "time: +2", 13, 10
ini_len     equ $ - ini_text

PKT_MAX     equ 64              ; хватает на 0x83 (5) и 0xA2 (14) с запасом

SendPtr:    dw 0
SendLen:    dw 0
SendCmd:    db 0
Csum:       db 0
WantCmd:    db 0
GotCmd:     db 0
LongCmd:    db 0
PktLen:     dw 0
PktBuf:     ds PKT_MAX

    savesna "test_ntp.sna", Start
