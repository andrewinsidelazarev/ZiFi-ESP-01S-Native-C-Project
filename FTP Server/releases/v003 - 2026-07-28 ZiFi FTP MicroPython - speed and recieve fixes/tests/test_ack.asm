    device zxspectrum48
    org 0x8000

Start:
    ld a, 2
    call 0x1601

    ld hl, msg_start
    call PrintString

    ; Инициализация ZiFi (режим API 1 + очистка RX) ОБЯЗАТЕЛЬНА до обмена,
    ; иначе очереди #C0EF/#C1EF/#BFEF неактивны и всё зависает.
    call InitZiFi

    ; Ждём готовности ESP: пакет READY (5A F0 00 00 F0), отбрасывая boot-мусор.
    call WaitReady

    ; Посылаем 5 байт: 5A 02 00 00 02 (CMD=0x02 SYS_INFO)
    ld hl, info_req
    ld b, 5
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

    ; Ждем ACK
Sync1:
    call ReadByte
    cp 0x5A
    jr nz, Sync1
    
    call ReadByte ; CMD
    cp 0xFE
    jr nz, Sync1
    
    call ReadByte ; LEN_L
    call ReadByte ; LEN_H
    call ReadByte ; CSUM

    ld hl, msg_busy
    call PrintString

    ; Ждем финальный пакет
Sync2:
    call ReadByte
    cp 0x5A
    jr nz, Sync2
    
    call ReadByte ; CMD
    call ReadByte ; LEN_L
    call ReadByte ; LEN_H

    ld hl, msg_final
    call PrintString

ReadData:
    call ReadByteTimeout
    jr c, HaltState
    rst 0x10
    jr ReadData

HaltState:
    jr HaltState

; Включить режим API 1 ZiFi и очистить очередь приёма (см. src/zifi_uart.asm).
InitZiFi:
    ld bc, 0xC7EF          ; ZIFI_CR
    ld a, 0xF1             ; включить режим API 1
    out (c), a
    ld a, 0xFF             ; запросить версию API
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
    ld bc, 0xC7EF
    ld a, 1                ; очистить очередь приёма ESP->Z80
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

; Читает байт с бесконечным ожиданием
ReadByte:
    ld bc, 0xC0EF
    in a, (c)
    or a
    jr z, ReadByte
    ld bc, 0xBFEF
    in a, (c)
    ret

; Читает байт с тайм-аутом (для конца пакета)
ReadByteTimeout:
    ld de, 50000
.wait:
    ld bc, 0xC0EF
    in a, (c)
    or a
    jr nz, .got_byte
    dec de
    ld a, d
    or e
    jr nz, .wait
    scf
    ret
.got_byte:
    ld bc, 0xBFEF
    in a, (c)
    or a
    ret

PrintString:
    ld a, (hl)
    or a
    ret z
    rst 0x10
    inc hl
    jr PrintString

msg_start:  db "Requesting SYS_INFO...", 13, 0
msg_nozifi: db "ZiFi not found!", 13, 0
msg_busy:  db "Got BUSY (0xFE)! Waiting for data...", 13, 0
msg_final: db "Final: ", 0
msg_err:   db "Error: No BUSY packet!", 13, 0

info_req:  db 0x5A, 0x02, 0x00, 0x00, 0x02

    savesna "test_ack.sna", Start
