; Точка входа приложения. PLUGIN обязан быть первым байтом по логическому адресу #8000.

PLUGIN:
        push ix
        ld a,(ix+29)                     ; устройство активной панели Wild Commander
        ld (ConfigPanelDevice),a
        ld a,1
        call WC_INT_PL                   ; запретить WC перерисовывать часы под нашим окном
        call WC_GEDPL
        call Ui_Open

        ld hl,UiStageConfig
        call Ui_SetStatus
        call Ui_Draw
        call Config_Load
        jr c,.config_error

        call Ui_BuildPort
        ld hl,UiStageZifi
        call Ui_SetStatus
        call Ui_Draw
        call Net_Start
        jr c,.network_error

        ld hl,UiStageListening
        call Ui_SetStatus
        call Ui_BuildAddress
        call Ui_Draw

.server_loop:
        ei
        call Server_Poll
        call WC_ESC
        jr nz,.exit
        halt
        jr .server_loop

.config_error:
        ld a,(ConfigError)
        cp 1
        ld hl,UiErrorSd
        jr z,.fatal
        cp 2
        ld hl,UiErrorDir
        jr z,.fatal
        cp 3
        ld hl,UiErrorIni
        jr z,.fatal
        ld hl,UiErrorConfig
        jr .fatal

.network_error:
        ld a,(NetError)
        cp 1
        ld hl,UiErrorNoZifi
        jr z,.fatal
        cp 2
        ld hl,UiErrorWifi
        jr z,.fatal
        cp 3
        ld hl,UiErrorIp
        jr z,.fatal
        ld hl,UiErrorServer

.fatal:
        call Ui_SetStatus
        call Ui_Draw
.fatal_wait:
        ei
        halt
        call WC_ESC
        jr z,.fatal_wait

.exit:
        call Net_Stop
        ld ix,FtpWindow
        call WC_RRESB
        ; При возврате Wild Commander сам восстанавливает настройки прерываний.
        xor a                            ; код возврата: обычный выход из плагина
        pop ix
        ret

        INCLUDE "ui.asm"
        INCLUDE "network.asm"
        INCLUDE "ftp_commands.asm"
