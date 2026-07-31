    device zxspectrum48
    org 0x8000

Start:
    ; Очистка экрана
    ld a, 2
    call 0x1601

    ld hl, msg_start
    call PrintString

    ; --- Инициализация ZiFi (ОБЯЗАТЕЛЬНА до любого обмена) ---
    ; Включаем режим API 1 и чистим очередь приёма. Без этого аппаратные
    ; очереди ZiFi (#C0EF/#C1EF/#BFEF) неактивны, #C0EF всегда возвращает 0,
    ; и ReadByte/waitTx зависают навсегда.
    call InitZiFi

    ; Ждём готовности ESP: пакет READY (5A F0 00 00 F0). Ищем пару 5A + F0,
    ; отбрасывая boot-мусор ROM. Только после READY ESP гарантированно слушает.
    call WaitReady

    ld hl, msg_ready
    call PrintString

    ; Посылаем 6 байт: 5A 00 01 00 4B 4A
    ; CMD=0x00 (ECHO), LEN=1, DATA='K', CSUM=0x4A (0x00 ^ 0x01 ^ 0x00 ^ 'K')
    ld hl, echo_req
    ld b, 6
SendLoop:
    push bc
.waitTx:
    ld bc, 0xC1EF
    in a, (c)
    or a
    jr z, .waitTx
    
    ld a, (hl)
    ld bc, 0xBFEF
    out (c), a
    inc hl
    pop bc
    djnz SendLoop

    ld hl, msg_wait
    call PrintString

    ; Ждем ответа
    ld hl, echo_resp
Sync1:
    call ReadByte
    cp 0x5A
    jr nz, Sync1
    
    ; Сохраняем 5A
    ld (hl), a
    inc hl
    
    ; Читаем оставшиеся 5 байт (CMD, LEN_L, LEN_H, DATA, CSUM)
    ld d, 5
RecvLoop:
    call ReadByte
    ld (hl), a
    inc hl
    dec d
    jr nz, RecvLoop

    ld hl, msg_done
    call PrintString

    ; Выводим полученный байт данных (смещение 4)
    ld a, (echo_resp + 4)
    rst 0x10

HaltState:
    jr HaltState

; Включить режим API 1 ZiFi и очистить очередь приёма. Повторяет ZiFi_Init
; из рабочего плагина (src/zifi_uart.asm). При отсутствии ZiFi печатает
; сообщение и останавливается.
InitZiFi:
    ld bc, 0xC7EF          ; ZIFI_CR
    ld a, 0xF1             ; включить режим API 1
    out (c), a
    ld a, 0xFF             ; запросить версию API
    out (c), a
    ld de, 0
.wait_ver:
    in a, (c)              ; A = версия (0xFF пока ZiFi не ответил/отсутствует)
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
    ld bc, 0xC7EF
    ld a, 1                ; команда 1 = очистить очередь приёма ESP->Z80
    out (c), a
    ret

; Опрос готовности ESP: посылаем PING (5A 04 00 00 04) и ждём READY (5A F0)
; с тайм-аутом; при тайм-ауте повторяем. ESP сам в линию НИЧЕГО не пишет,
; поэтому мусора в потоке нет, а повтор закрывает время загрузки ESP.
WaitReady:
.attempt:
    ld hl, ping_req
    ld b, 5
    call SendBlock
.sync:
    call ReadByteTO
    jr c, .attempt         ; тайм-аут -> ещё один PING
    cp 0x5A
    jr nz, .sync
    call ReadByteTO        ; CMD
    jr c, .attempt
    cp 0xF0
    jr nz, .sync           ; не READY -> ищем следующий SYNC
    call ReadByteTO        ; LEN_L
    call ReadByteTO        ; LEN_H
    call ReadByteTO        ; CSUM
    ret

; Передать B байтов из HL в UART ZiFi.
SendBlock:
    push bc
.waitTx:
    ld bc, 0xC1EF
    in a, (c)
    or a
    jr z, .waitTx
    ld a, (hl)
    ld bc, 0xBFEF
    out (c), a
    inc hl
    pop bc
    djnz SendBlock
    ret

; Читает байт с тайм-аутом. CF=1 — не дождались.
ReadByteTO:
    ld de, 50000
.wait:
    ld bc, 0xC0EF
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
    ld bc, 0xBFEF
    in a, (c)
    or a
    ret

ping_req:  db 0x5A, 0x04, 0x00, 0x00, 0x04

ReadByte:
    ld bc, 0xC0EF
    in a, (c)
    or a
    jr z, ReadByte
    ld bc, 0xBFEF
    in a, (c)
    ret

PrintString:
    ld a, (hl)
    or a
    ret z
    rst 0x10
    inc hl
    jr PrintString

msg_start:  db "Testing ECHO via UART...", 13, 0
msg_nozifi: db "ZiFi not found!", 13, 0
msg_ready:  db "ESP ready.", 13, 0
msg_wait:  db "Wait...", 13, 0
msg_done:  db "Data: ", 0

echo_req:  db 0x5A, 0x00, 0x01, 0x00, "K", 0x4A
echo_resp: ds 6

    savesna "test_echo.sna", Start
