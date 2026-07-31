; Обмен с UART ZiFi в TS-Config.
; Постоянный порт данных #BFEF выбран намеренно: здесь нельзя применять OUTI,
; потому что меняющийся старший байт адреса способен задеть другие устройства
; с неполной дешифрацией портов.

ZIFI_CR        equ #C7EF
ZIFI_DR        equ #BFEF
ZIFI_RX_COUNT  equ #C0EF
ZIFI_TX_FREE   equ #C1EF

ZIFI_LINE_SIZE equ 192

; Обнаружить ZiFi, включить режим API 1 и очистить очередь приёма.
; Выход: CF=0 — устройство найдено, CF=1 — устройство отсутствует.
ZiFi_Init:
        ld bc,ZIFI_CR
        ld a,#F1
        out (c),a
        ld a,#FF
        out (c),a
        ld de,0
.wait_version:
        in a,(c)
        cp #FF
        jr nz,.present
        dec de
        ld a,d
        or e
        jr nz,.wait_version
        xor a
        ld (ZifiPresent),a
        scf
        ret
.present:
        ld (ZifiVersion),a
        ld a,1
        ld (ZifiPresent),a
        call ZiFi_ClearRx
        or a
        ret

ZiFi_ClearRx:
        ld bc,ZIFI_CR
        ld a,1
        out (c),a
        ret

ZiFi_ClearTx:
        ld bc,ZIFI_CR
        ld a,2
        out (c),a
        ret

; DE задаёт величину тайм-аута. Программный предел равен DE << 11 опросов.
ZiFi_SetTimeout:
        ld (ZiFiTimeout),de
        xor a
        ld (ZiFiTimeout+2),a
        ld b,11
.shift:
        ld hl,(ZiFiTimeout)
        add hl,hl
        ld (ZiFiTimeout),hl
        ld a,(ZiFiTimeout+2)
        adc a,a
        ld (ZiFiTimeout+2),a
        djnz .shift
        ret

; Выход: CF=1 — время осталось, CF=0 — тайм-аут истёк.
ZiFi_CheckTimeout:
        push hl
        ld hl,(ZiFiTimeout)
        ld a,h
        or l
        jr nz,.dec_low
        ld a,(ZiFiTimeout+2)
        or a
        jr z,.expired
        dec a
        ld (ZiFiTimeout+2),a
.dec_low:
        dec hl
        ld (ZiFiTimeout),hl
        pop hl
        scf
        ret
.expired:
        pop hl
        or a
        ret

; Выход: CF=1 и A=байт либо CF=0, если очередь пуста.
ZiFi_GetChar:
        ld bc,ZIFI_RX_COUNT
        in a,(c)
        or a
        ret z
        ld bc,ZIFI_DR
        in a,(c)
        scf
        ret

; HL — приёмник. Прочитать через INIR все байты, находящиеся сейчас в очереди.
; В TS-Config все старшие байты порта ниже #C0 выбирают очередь данных ZiFi,
; поэтому B одновременно служит безопасным счётчиком INIR.
; Выход: A — число байтов от 0 до #BF.
ZiFi_ReadBurst:
        push bc
        ld bc,ZIFI_RX_COUNT
        in a,(c)
        or a
        jr z,.empty
        cp #C0
        jr c,.count_ok
        ld a,#BF
.count_ok:
        ld (ZiFiBurstCount),a
        ld b,a
        ld c,#EF
        inir
        ld a,(ZiFiBurstCount)
        pop bc
        or a
        ret
.empty:
        pop bc
        xor a
        ret

; A — байт. Выход: CF=0 — отправлен, CF=1 — тайм-аут передачи.
ZiFi_PutChar:
        push bc
        push de
        push af
        ld de,0
.wait:
        ld bc,ZIFI_TX_FREE
        in a,(c)
        or a
        jr nz,.space
        dec de
        ld a,d
        or e
        jr nz,.wait
        pop af
        pop de
        pop bc
        scf
        ret
.space:
        pop af
        ld bc,ZIFI_DR
        out (c),a
        pop de
        pop bc
        or a
        ret

; HL — строка байтов с нулём. Выход: CF=1 при тайм-ауте.
ZiFi_PutZ:
        ld a,(hl)
        or a
        ret z
        push hl
        call ZiFi_PutChar
        pop hl
        ret c
        inc hl
        jr ZiFi_PutZ

; HL — буфер, BC — длина. Выход: CF=1 при тайм-ауте.
ZiFi_PutBlock:
        ld a,b
        or c
        ret z
.loop:
        ld a,(hl)
        call ZiFi_PutChar
        ret c
        inc hl
        dec bc
        ld a,b
        or c
        jr nz,.loop
        or a
        ret

; Прочитать одну строку AT до CR/LF. LF отбрасывается, CR сохраняется.
; Вызывающая сторона должна заранее запустить ZiFiTimeout. При тайм-ауте
; возвращается неполная строка.
ZiFi_ReadLine:
        ld hl,ZiFiLine
.loop:
        call ZiFi_GetChar
        jr nc,.idle
        cp 10
        jr z,.done
        ld (hl),a
        inc hl
        ld a,h
        cp high (ZiFiLine+ZIFI_LINE_SIZE-1)
        jr c,.loop
        jr nz,.done
        ld a,l
        cp low (ZiFiLine+ZIFI_LINE_SIZE-1)
        jr c,.loop
.done:
        xor a
        ld (hl),a
        ret
.idle:
        call ZiFi_CheckTimeout
        jr c,.loop
        xor a
        ld (hl),a
        ret

; DE — искомая строка, HL — исходная строка. Z, если искомая строка — префикс.
Str_Prefix:
.loop:
        ld a,(de)
        or a
        ret z
        ld b,a
        ld a,(hl)
        cp b
        ret nz
        inc de
        inc hl
        jr .loop

; DE — искомая строка, HL — исходная строка. Z, если найдено вхождение.
Str_Contains:
        ld (NeedlePtr),de
.next:
        ld a,(hl)
        or a
        jr z,.no
        push hl
        ld de,(NeedlePtr)
        call Str_Prefix
        pop hl
        ret z
        inc hl
        jr .next
.no:
        or 1
        ret

; Дождаться завершающего OK. Строка WIFI CONNECTED не завершает команду CWJAP.
; Выход: Z — успех, NZ — ошибка или тайм-аут.
ZiFi_WaitOk:
        call ZiFi_ReadLine
        ld a,(ZiFiLine)
        or a
        jr z,.timeout
        call Net_ObserveWaitLine
        ld hl,ZiFiLine
        ld de,TokError
        call Str_Contains
        jr z,.failed
        ld hl,ZiFiLine
        ld de,TokFail
        call Str_Contains
        jr z,.failed
        ld hl,ZiFiLine
        ld de,TokOk
        call Str_Prefix
        ret z
        jr ZiFi_WaitOk
.timeout:
        ld a,1
        or a
        ret
.failed:
        ld a,2
        or a
        ret

; HL — команда AT, DE — величина тайм-аута. Выход: Z — успех.
ZiFi_SendWait:
        push de
        call ZiFi_PutZ
        pop de
        jr c,.txfail
        call ZiFi_SetTimeout
        jp ZiFi_WaitOk
.txfail:
        ld a,3
        or a
        ret

; Дождаться необрамлённого приглашения '>' от CIPSEND.
; Выход: Z — приглашение получено, NZ — ошибка или тайм-аут.
ZiFi_WaitPrompt:
.loop:
        call ZiFi_GetChar
        jr nc,.idle
        cp '>'
        ret z
        jr .loop
.idle:
        call ZiFi_CheckTimeout
        jr c,.loop
        ld a,1
        or a
        ret

; После блока данных дождаться SEND OK или ERROR.
ZiFi_WaitSendOk:
        call ZiFi_ReadLine
        ld a,(ZiFiLine)
        or a
        jr z,.timeout
        call Net_ObserveWaitLine
        ld hl,ZiFiLine
        ld de,TokSendOk
        call Str_Prefix
        ret z
        ld hl,ZiFiLine
        ld de,TokError
        call Str_Contains
        jr z,.timeout
        jr ZiFi_WaitSendOk
.timeout:
        ld a,1
        or a
        ret

TokOk:          db "OK",0
TokError:       db "ERROR",0
TokFail:        db "FAIL",0
TokConnect:     db "CONNECT",0
TokSendOk:      db "SEND OK",0

ZifiPresent:    db 0
ZifiVersion:    db 0
ZiFiBurstCount: db 0
ZiFiTimeout:    ds 3
NeedlePtr:      dw 0
ZiFiLine:       ds ZIFI_LINE_SIZE
