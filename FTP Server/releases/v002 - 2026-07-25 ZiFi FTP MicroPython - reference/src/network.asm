; Настройка ESP8266 через AT, управляющий сокет FTP и пассивный приём TCP.
;
; Модуль связывает три уровня протокола:
;   1. байтовую очередь UART ZiFi (низкий уровень находится в zifi_uart.asm);
;   2. многоканальный TCP интерфейс ESP AT с номерами соединений 0..4;
;   3. управляющий и активный data-каналы FTP.
;
; В режиме AT+CIPRECVMODE=1 ESP хранит TCP-данные внутри своего окна и сообщает
; только строку +IPD,<id>,<длина>. Плагин забирает ровно известное число байтов
; через AT+CIPRECVDATA. Это создаёт TCP backpressure во время медленной записи SD
; и не требует держать весь загружаемый файл в памяти ZX.
;
; FTP работает только в активном режиме: ESP слушает порт управления, а перед
; LIST/RETR/STOR сам открывает исходящее TCP-соединение к адресу, полученному
; от клиента командой PORT или EPRT.

EVENT_BUFFER_SIZE equ 48
AT_BUFFER_SIZE    equ 192

; Полностью подготовить ZiFi и открыть TCP-сервер FTP.
; Последовательность: UART -> echo -> GMR -> Wi-Fi -> DHCP -> CIPMUX ->
; CIPRECVMODE -> CIPSERVER. Выход: CF=0 — сервер готов; CF=1 — ошибка,
; а NetError содержит код этапа для пользовательского интерфейса.
Net_Start:
        xor a
        ld (NetError),a
        call ZiFi_Init
        jr nc,.zifi_ok
        ld a,1
        ld (NetError),a
        scf
        ret
.zifi_ok:
        ld hl,UiStageWifiSync
        call Ui_SetStatus
        call Ui_Draw
        call ZiFi_ClearRx

        ; ATE0 повторяется только для синхронизации очередей ZiFi и ESP после
        ; запуска плагина; это не ветка совместимости с AT ниже 1.7.
        ld b,3
.echo_retry:
        push bc
        ld hl,CmdAte0
        ld de,40
        call ZiFi_SendWait
        pop bc
        jr z,.echo_ok
        djnz .echo_retry
.echo_ok:
        call Net_QueryVersion
        jp c,.firmware_marked_fail

        ; SYSMSG_DEF мог быть сохранён другой программой с bit1=1. Тогда ESP
        ; сообщает +LINK_CONN вместо ожидаемого <id>,CONNECT. Для текущего сеанса
        ; принудительно выбираем документированный совместимый формат событий.
        ld hl,CmdSysmsgV17
        ld de,100
        call ZiFi_SendWait
        jr z,.sysmsg_ok
        ; В поддерживаемой ветке ESP-AT 2.x суффиксы CUR/DEF объединены.
        ld hl,CmdSysmsgV2
        ld de,100
        call ZiFi_SendWait
        jp nz,.firmware_fail
.sysmsg_ok:

        ld hl,CmdCwmode
        ld de,80
        call ZiFi_SendWait
        jp nz,.wifi_fail
        ld hl,CmdAutoconn
        ld de,80
        call ZiFi_SendWait
        jp nz,.wifi_fail

        ld hl,UiStageWifiJoin
        call Ui_SetStatus
        call Ui_Draw
        ld hl,CmdQuitAp
        ld de,80
        call ZiFi_SendWait                ; ERROR без текущего соединения безвреден
        ld hl,CmdCwjap
        ld de,1200
        call ZiFi_SendWait
        jp nz,.wifi_fail

        ld hl,UiStageDhcp
        call Ui_SetStatus
        call Ui_Draw
        xor a
        ld (IpRetryCount),a
.ip_retry:
        call Net_QueryIp
        jr nc,.ip_ready
        ld a,(IpRetryCount)
        inc a
        ld (IpRetryCount),a
        cp 8
        jr nc,.ip_fail
        call Net_DhcpPause
        jr .ip_retry
.ip_ready:

        ld hl,UiStageFtp
        call Ui_SetStatus
        call Ui_BuildAddress
        call Ui_Draw
        ld hl,CmdMux
        ld de,100
        call ZiFi_SendWait
        jr nz,.server_fail
        ld hl,CmdPassive
        ld de,100
        call ZiFi_SendWait
        jr nz,.firmware_fail
        ; Явно запретить добавление remote IP/port в уведомление +IPD, чтобы
        ; строковый заголовок имел единственный поддерживаемый формат.
        ld hl,CmdDinfoOff
        ld de,100
        call ZiFi_SendWait
        jr nz,.firmware_fail
        ; Состояние сервера очищается до открытия listener. CONNECT может прийти
        ; сразу после CIPSERVER и не должен быть стёрт последующим сбросом.
        call Server_ResetState
        call BuildServerCommand
        ld hl,AtCommand
        ld de,100
        call ZiFi_SendWait
        jr nz,.server_fail
        call BuildTimeoutCommand
        ld hl,AtCommand
        ld de,100
        call ZiFi_SendWait
        jr nz,.server_fail

        or a
        ret
.wifi_fail:
        ld a,2
        jr .fail
.ip_fail:
        ld a,3
        jr .fail
.server_fail:
        ld a,4
        jr .fail
.firmware_fail:
        call Net_MarkUnsupported
.firmware_marked_fail:
        ld a,5
.fail:
        ld (NetError),a
        scf
        ret

; Остановить listener ESP при выходе из плагина штатной командой CIPSERVER=0.
Net_Stop:
        ld a,(ZifiPresent)
        or a
        ret z
        ld hl,UiStageStopping
        call Ui_SetStatus
        call Ui_Draw
        ld hl,CmdServerOff
        ld de,40
        call ZiFi_SendWait
        ret

; Пауза между опросами DHCP. Значение 50 соответствует примерно 1,5 секунды
; на штатной скорости и не зависит от кадровых прерываний Wild Commander.
Net_DhcpPause:
        ld de,50
        call ZiFi_SetTimeout
.wait:
        call ZiFi_CheckTimeout
        jr c,.wait
        ret

; Прочитать `AT version:` из AT+GMR, показать его в окне и разрешить работу
; только для ветки 1.7 и новее. Номер модели ESP-01/ESP-01S здесь намеренно не
; угадывается: GMR сообщает прошивку, но не надёжную аппаратную ревизию модуля.
Net_QueryVersion:
        xor a
        ld (EspVersionSeen),a
        ld (EspVersionSupported),a
        ld hl,CmdGmr
        call ZiFi_PutZ
        jr c,.unsupported
        ld de,100
        call ZiFi_SetTimeout
.line:
        call ZiFi_ReadLine
        ld a,(ZiFiLine)
        or a
        jr z,.unsupported
        call Net_ObserveWaitLine
        ld hl,ZiFiLine
        ld de,TokAtVersion
        call Str_Prefix
        jr nz,.not_version
        call Net_ParseVersionLine
.not_version:
        ld hl,ZiFiLine
        ld de,TokError
        call Str_Contains
        jr z,.unsupported
        ld hl,ZiFiLine
        ld de,TokOk
        call Str_Prefix
        jr nz,.line
        ld a,(EspVersionSeen)
        or a
        ; Поздний OK от одной из попыток ATE0 может предшествовать ответу GMR.
        ; До появления строки AT version такой OK не завершает запрос версии.
        jr z,.line
        ld a,(EspVersionSupported)
        or a
        jr z,.unsupported
        ld hl,EspVersionText
        call Ui_SetFirmware
        call Ui_Draw
        or a
        ret
.unsupported:
        call Net_MarkUnsupported
        scf
        ret

; Разобрать начало версии вида `1.7.6.0(...)`. Для совместимости достаточно
; major/minor; отображаемая строка копируется до первого постороннего символа.
Net_ParseVersionLine:
        ld hl,ZiFiLine+11                ; длина литерала `AT version:`
        ld a,(hl)
        sub '0'
        cp 10
        ret nc
        ld b,a                           ; major ветки ESP AT
        inc hl
        ld a,(hl)
        cp '.'
        ret nz
        inc hl
        ld a,(hl)
        sub '0'
        cp 10
        ret nc
        ld c,0
.minor:
        ld a,(hl)
        cp '0'
        jr c,.minor_done
        cp '9'+1
        jr nc,.minor_done
        sub '0'
        ld d,a
        ld a,c
        add a,a
        ld e,a
        add a,a
        add a,a
        add a,e
        add a,d
        ld c,a                           ; полный minor ветки ESP AT
        inc hl
        jr .minor
.minor_done:
        ld a,1
        ld (EspVersionSeen),a
        ld a,b
        cp 2
        jr nc,.supported
        cp 1
        jr nz,.copy
        ld a,c
        cp 7
        jr c,.copy
.supported:
        ld a,1
        ld (EspVersionSupported),a
.copy:
        ld hl,ZiFiLine+11
        ld de,EspVersionText
        ld b,15
.copy_one:
        ld a,(hl)
        cp '.'
        jr z,.store
        cp '0'
        jr c,.done
        cp '9'+1
        jr nc,.done
.store:
        ld (de),a
        inc hl
        inc de
        djnz .copy_one
.done:
        xor a
        ld (de),a
        ret

; Дописать явную пометку к найденной неподдерживаемой версии либо показать её отдельно,
; если строка GMR не распознана.
Net_MarkUnsupported:
        ld a,(EspVersionSeen)
        or a
        jr z,.only_mark
        ld de,EspVersionText
.find_end:
        ld a,(de)
        or a
        jr z,.append
        inc de
        jr .find_end
.append:
        ld a,' '
        ld (de),a
        inc de
        ld hl,TokNotSupported
        call CopyZ
        jr .show
.only_mark:
        ld hl,TokNotSupported
        ld de,EspVersionText
        call CopyZ
.show:
        ld hl,EspVersionText
        call Ui_SetFirmware
        jp Ui_Draw

; Запросить адрес станции универсальной командой AT+CIFSR.
Net_QueryIp:
        ld hl,CmdCifsr
        jp Net_QueryIpCommand

; HL — команда запроса адреса. Основной ответ имеет вид
; +CIFSR:STAIP,"192.168.1.2"; отдельная строка IPv4 также безопасно разбирается.
Net_QueryIpCommand:
        xor a
        ld (LocalIp),a
        call ZiFi_PutZ
        jr c,.failed
        ld de,300
        call ZiFi_SetTimeout
.line:
        call ZiFi_ReadLine
        ld a,(ZiFiLine)
        or a
        jr z,.failed
        ld hl,ZiFiLine
        ld de,TokOk
        call Str_Prefix
        jr z,.finish
        ld hl,ZiFiLine
        ld de,TokError
        call Str_Contains
        jr z,.failed
        ld hl,ZiFiLine
        ld de,TokFail
        call Str_Contains
        jr z,.failed
        ld hl,ZiFiLine
        call Net_ParseIpLine
        jr .line
.finish:
        ld hl,LocalIp
        call ValidateIpv4Text
        jr c,.failed
        ld hl,LocalIp
        ld de,TokZeroIp
        call String_Equals
        jr z,.failed
        or a
        ret
.failed:
        scf
        ret

; Разбирать помеченную строку STAIP и допустимую отдельную строку IPv4.
; Другие строки с адресами, например STAMAC, намеренно пропускаются.
Net_ParseIpLine:
        push hl
        ld de,TokStaIp
        call Str_Contains
        pop hl
        jr z,Net_ExtractIpv4
.skip:
        ld a,(hl)
        cp ' '
        jr z,.one
        cp 9
        jr z,.one
        cp 13
        jr z,.one
        cp '"'
        jr z,.one
        cp '0'
        jr c,.failed
        cp '9'+1
        jr c,Net_ExtractIpv4
.failed:
        scf
        ret
.one:
        inc hl
        jr .skip

; Найти в строке IPv4 и копировать его в LocalIp только после полной проверки.
; Это не позволяет строке IPv6 или MAC затереть уже найденный адрес станции.
Net_ExtractIpv4:
.scan:
        ld a,(hl)
        or a
        jr z,.failed
        cp '0'
        jr c,.next
        cp '9'+1
        jr c,.candidate
.next:
        inc hl
        jr .scan
.candidate:
        ld (IpScanPointer),hl
        ld de,IpCandidate
        ld b,15
.copy:
        ld a,(hl)
        cp '.'
        jr z,.store
        cp '0'
        jr c,.terminate
        cp '9'+1
        jr nc,.terminate
.store:
        ld (de),a
        inc de
        inc hl
        djnz .copy
        ; После максимально длинного IPv4 цифра или точка означают переполнение.
        ld a,(hl)
        cp '.'
        jr z,.bad_candidate
        cp '0'
        jr c,.terminate
        cp '9'+1
        jr c,.bad_candidate
.terminate:
        xor a
        ld (de),a
        ld hl,IpCandidate
        call ValidateIpv4Text
        jr c,.bad_candidate
        ld hl,IpCandidate
        ld de,TokZeroIp
        call String_Equals
        jr z,.bad_candidate
        ld hl,IpCandidate
        ld de,LocalIp
        call CopyZ
        or a
        ret
.bad_candidate:
        ld hl,(IpScanPointer)
        inc hl
        jr .scan
.failed:
        scf
        ret

; Собрать "AT+CIPSERVER=1,21\r\n" в AtCommand.
BuildServerCommand:
        ld de,AtCommand
        ld hl,CmdServerPrefix
        call CopyZNoTerm
        ld hl,(FtpPort)
        call U16_ToDec
        jp At_EndLine

; Собрать "AT+CIPSTO=600\r\n". Тайм-аут относится к серверному
; управляющему сокету ESP и не заменяет программные тайм-ауты UART.
BuildTimeoutCommand:
        ld de,AtCommand
        ld hl,CmdTimeoutPrefix
        call CopyZNoTerm
        ld hl,(FtpTimeout)
        call U16_ToDec
        jp At_EndLine

; Завершить строящуюся AT-команду байтами CR, LF и нулём строки.
; Вход: DE — первый свободный байт AtCommand; выход: строка готова к ZiFi_PutZ.
At_EndLine:
        ld a,13
        ld (de),a
        inc de
        ld a,10
        ld (de),a
        inc de
        xor a
        ld (de),a
        ret

; Сбросить состояние FTP/TCP после успешного запуска listener. Значение #FF
; означает, что соответствующий номер соединения ESP ещё не назначен.
Server_ResetState:
        xor a
        ld (EventLength),a
        ld (DeferredConnectMask),a
        ld (CommandLength),a
        ld (LoggedIn),a
        ld (UserAccepted),a
        ld (DataReady),a
        ld (TransferActive),a
        ld (DataClosed),a
        ld (RenamePending),a
        ld (IpRetryCount),a
        ld hl,PassivePending
        ld b,10
.clear_pending:
        ld (hl),a
        inc hl
        djnz .clear_pending
        ld a,#FF
        ld (ControlId),a
        ld (DataId),a
        ld hl,CwdPath
        ld (hl),'/'
        inc hl
        ld (hl),0
        xor a
        ld (CwdDepth),a
        ret

; В каждом кадре разобрать уведомления UART и затем забрать один или несколько
; блоков управляющего TCP-канала из внутреннего буфера ESP.
Server_Poll:
.next:
        call Server_ReadOnce
        jr nz,.next
        call Deferred_ProcessConnect
        jr nz,.next
        call Passive_DrainControl
        jr nz,.next
        ret

; Снять полную копию аппаратной очереди и передать её строковому обработчику.
; В пассивном режиме здесь находятся только ответы AT, +IPD без payload и события.
Server_ReadOnce:
        ld hl,RxBurstBuffer
        call ZiFi_ReadBurst
        or a
        ret z
        ld b,a
        ld hl,RxBurstBuffer
.loop:
        ld a,(hl)
        inc hl
        push hl
        push bc
        call Event_Feed
        pop bc
        pop hl
        djnz .loop
        ld a,1
        or a
        ret

; Строки ESP накапливаются для +IPD,<id>,<len> и событий CONNECT/CLOSED.
; Ответы OK/ERROR здесь тоже могут проходить, но Event_Handle отбрасывает строки,
; не начинающиеся с допустимого номера соединения и запятой.
Event_Feed:
        ld c,a
        ld a,(EventLength)
        cp EVENT_BUFFER_SIZE-1
        jr nc,.reset
        ld e,a
        ld d,0
        ld hl,EventBuffer
        add hl,de
        ld (hl),c
        inc a
        ld (EventLength),a
        ld a,c
        cp 10
        ret nz
        xor a
        ld (hl),a
        call Event_Handle
.reset:
        xor a
        ld (EventLength),a
        ret

; Применить асинхронное событие сокета ESP.
; Первый CONNECT становится управляющим FTP-каналом и получает приветствие 220.
; CONNECT с номером ожидаемого DataId подтверждает активный data-канал. Любой
; лишний клиент получает 421 и закрывается, не нарушая текущую передачу.
Event_Handle:
        ld hl,EventBuffer
        ld de,TokIpd
        call Str_Prefix
        jr nz,.socket_event
        ld hl,EventBuffer
        jp Passive_NoticeLine
.socket_event:
        ld a,(EventBuffer)
        sub '0'
        cp 5
        ret nc
        ld (EventLink),a
        ld a,(EventBuffer+1)
        cp ','
        ret nz
        ld hl,EventBuffer+2
        ld de,TokClosed
        call Str_Contains
        jr z,.closed
        ld hl,EventBuffer+2
        ld de,TokConnectFail
        call Str_Prefix
        jr z,.closed
        ld hl,EventBuffer+2
        call SocketEvent_IsConnect
        ret nz
        jp Event_HandleConnect
.closed:
        call Deferred_ClearEventLink
        ld a,(EventLink)
        ld b,a
        ld a,(ControlId)
        cp b
        jr nz,.data_closed
        call Data_Close
        jp Control_Forget
.data_closed:
        ld a,(DataId)
        cp b
        ret nz
        ld a,1
        ld (DataClosed),a
        xor a
        ld (DataConnected),a
        ret

; Применить событие CONNECT, уже прочитанное обычным либо синхронным парсером.
; Синхронный парсер вызывает эту функцию позже через Deferred_ProcessConnect,
; чтобы не вклинивать CIPSEND внутрь незавершённой AT-команды.
Event_HandleConnect:
        call Deferred_ClearEventLink
        ld a,(ControlId)
        cp #FF
        jr z,.accept_event
        ld b,a
        ld a,(EventLink)
        cp b
        ; После потерянного CLOSED ESP может выдать новому сокету тот же номер.
        jr z,.replace_event
        ld b,a
        ld a,(DataId)
        cp b
        jr z,.data_connect

        ; Сервер однопользовательский. Лишний control-канал не должен
        ; вытеснять текущую сессию во время пакетного скачивания.
        ld a,(EventLink)
        push af
        ld hl,Reply421Busy
        ld bc,Reply421BusyLen
        call Net_Send
        pop af
        jp Link_Close
.replace_event:
        ; Только повторное назначение уже занятого id может содержать старый
        ; пассивный остаток. Для первого либо отложенного CONNECT счётчик нельзя
        ; стирать: за время ожидания клиент уже мог прислать USER.
        ld a,(EventLink)
        call Passive_PendingPtr
        xor a
        ld (hl),a
        inc hl
        ld (hl),a
.accept_event:
        ld a,(EventLink)
        ld (ControlId),a
        xor a
        ld (LoggedIn),a
        ld (UserAccepted),a
        ld (RenamePending),a
        ld (CommandLength),a
        ld (DataReady),a
        call Fs_ResetRoot
        ld hl,UiClientConnected
        call Ui_SetClient
        call Ui_Draw
        ld hl,Reply220
        ld bc,Reply220Len
        call Control_Send
        ret
.data_connect:
        ld a,1
        ld (DataConnected),a
        ret

; Учесть CLOSED, прочитанный синхронным ожиданием ответа AT. Без этого строка
; исчезает до фонового разборщика, и следующий FTP-клиент остаётся без 220.
; Эта функция вызывается ZiFi_WaitOk/ZiFi_WaitSendOk для каждой принятой строки,
; потому что синхронное ожидание и Server_Poll читают одну физическую очередь.
Net_ObserveWaitLine:
        ld hl,ZiFiLine
        ld de,TokIpd
        call Str_Prefix
        jr nz,.socket_event
        ld hl,ZiFiLine
        jp Passive_NoticeLine
.socket_event:
        ld a,(ZiFiLine)
        sub '0'
        cp 5
        ret nc
        ld (EventLink),a
        ld a,(ZiFiLine+1)
        cp ','
        ret nz
        ld hl,ZiFiLine+2
        ld de,TokClosed
        call Str_Contains
        jr z,.closed
        ld hl,ZiFiLine+2
        ld de,TokConnectFail
        call Str_Prefix
        jr z,.closed
        ld hl,ZiFiLine+2
        call SocketEvent_IsConnect
        ret nz
        ld a,(EventLink)
        jp Deferred_SetConnect
.closed:
        call Deferred_ClearEventLink
        ld a,(EventLink)
        ld b,a
        ld a,(ControlId)
        cp b
        jr nz,.data_closed
        jp Control_Forget
.data_closed:
        ld a,(DataId)
        cp b
        ret nz
        ld a,1
        ld (DataClosed),a
        xor a
        ld (DataConnected),a
        ret

; Проверить точное событие CONNECT с допустимым завершающим CR либо нулём.
; Частичное совпадение запрещено: CONNECT FAIL является отдельным событием ошибки.
SocketEvent_IsConnect:
        ld de,TokConnect
        call Str_Prefix
        ret nz
        ld a,(hl)
        cp 13
        ret z
        or a
        ret

; Сохранить CONNECT, замеченный внутри ожидания OK/SEND OK/CIPSEND prompt.
; Битовая маска удерживает события всех пяти link id до возврата в Server_Poll.
Deferred_SetConnect:
        ld (EventLink),a
        call Deferred_LinkMask
        ld b,a
        ld a,(DeferredConnectMask)
        or b
        ld (DeferredConnectMask),a
        ret

; Удалить отложенный CONNECT для EventLink, например если следом уже пришёл CLOSED.
Deferred_ClearEventLink:
        ld a,(EventLink)
        call Deferred_LinkMask
        cpl
        ld b,a
        ld a,(DeferredConnectMask)
        and b
        ld (DeferredConnectMask),a
        ret

; Преобразовать link id 0..4 в отдельный бит.
Deferred_LinkMask:
        ld e,a
        ld d,0
        ld hl,DeferredLinkMasks
        add hl,de
        ld a,(hl)
        ret

; Обработать один CONNECT после завершения синхронной AT-команды.
; Выход: NZ — событие обработано, Z — очередь пуста.
Deferred_ProcessConnect:
        ld a,(DeferredConnectMask)
        or a
        ret z
        bit 0,a
        jr nz,.link0
        bit 1,a
        jr nz,.link1
        bit 2,a
        jr nz,.link2
        bit 3,a
        jr nz,.link3
        res 4,a
        ld (DeferredConnectMask),a
        ld a,4
        jr .dispatch
.link0:
        res 0,a
        ld (DeferredConnectMask),a
        xor a
        jr .dispatch
.link1:
        res 1,a
        ld (DeferredConnectMask),a
        ld a,1
        jr .dispatch
.link2:
        res 2,a
        ld (DeferredConnectMask),a
        ld a,2
        jr .dispatch
.link3:
        res 3,a
        ld (DeferredConnectMask),a
        ld a,3
.dispatch:
        ld (EventLink),a
        call Event_HandleConnect
        ld a,1
        or a
        ret

; Принять строку пассивного уведомления `+IPD,<id>,<total_len>` и сохранить
; полный текущий объём буфера соответствующего соединения ESP.
; Вход: HL — начало строки.
Passive_NoticeLine:
        ld de,5                           ; длина литерала `+IPD,`
        add hl,de
        ld a,(hl)
        sub '0'
        cp 5
        ret nc
        ld (EventLink),a
        inc hl
        ld a,(hl)
        cp ','
        ret nz
        inc hl
        ld de,0
        ld (PassiveNoticeLength),de
        xor a
        ld (PassiveDigits),a
.digit:
        ld a,(hl)
        cp '0'
        jr c,.done
        cp '9'+1
        jr nc,.done
        sub '0'
        ld c,a
        push hl
        ld hl,(PassiveNoticeLength)
        add hl,hl
        ld de,hl
        add hl,hl
        add hl,hl
        add hl,de
        ld e,c
        ld d,0
        add hl,de
        ld (PassiveNoticeLength),hl
        pop hl
        inc hl
        ld a,1
        ld (PassiveDigits),a
        jr .digit
.done:
        ld a,(PassiveDigits)
        or a
        ret z
        ld a,(EventLink)
        call Passive_PendingPtr
        ld de,(PassiveNoticeLength)
        ld (hl),e
        inc hl
        ld (hl),d
        ret

; Получить адрес 16-битного счётчика пассивных данных для link id из A.
Passive_PendingPtr:
        add a,a
        ld e,a
        ld d,0
        ld hl,PassivePending
        add hl,de
        ret

; Получить число ожидающих байтов выбранного link id.
; Вход: A — link id; выход: HL — длина.
Passive_GetPending:
        call Passive_PendingPtr
        ld e,(hl)
        inc hl
        ld d,(hl)
        ex de,hl
        ret

; Забрать очередной блок управляющего канала и только после полного ответа AT
; передать его командному разборщику. Отдельный буфер допускает вложенный STOR.
; Выход: NZ — был обработан блок, Z — ожидающих данных нет.
Passive_DrainControl:
        ld a,(ControlId)
        cp #FF
        ret z
        call Passive_GetPending
        ld a,h
        or l
        ret z
        ld bc,256
        ld a,h
        or a
        jr nz,.length_ready
        ld c,l
        ld b,0
.length_ready:
        ld a,(ControlId)
        ld hl,ControlRxBuffer
        call Passive_Read
        jr c,.failed
        ld (ControlFeedCount),bc
        ld hl,ControlRxBuffer
        ld (ControlFeedPointer),hl
.feed:
        ld hl,(ControlFeedCount)
        ld a,h
        or l
        jr z,.progress
        ld a,(ControlId)
        cp #FF
        jr z,.progress
        ld hl,(ControlFeedPointer)
        ld a,(hl)
        inc hl
        ld (ControlFeedPointer),hl
        ld hl,(ControlFeedCount)
        dec hl
        ld (ControlFeedCount),hl
        call Command_Feed
        jr .feed
.failed:
        call Control_Forget
.progress:
        ld a,1
        or a
        ret

; Прочитать двоичный блок через `AT+CIPRECVDATA=<id>,<len>`.
; Вход: A — link id, BC — запрос 1..512, HL — приёмник в странице плагина.
; Выход: CF=0 и BC=фактическая длина либо CF=1 при ошибке/тайм-ауте.
Passive_Read:
        ld (PassiveReadLink),a
        ld (PassiveRequest),bc
        ld (PassiveTarget),hl
        call BuildReceiveCommand
        ld hl,AtCommand
        call ZiFi_PutZ
        jp c,.failed
        ld de,200
        call ZiFi_SetTimeout
        xor a
        ld (PassiveLineLength),a
        ld hl,TokRecvHeader
        ld (PassiveMatchPointer),hl
.find_header:
        call ZiFi_GetChar
        jr nc,.header_idle
        ld (PassiveByte),a
        ld c,a
        ld a,(PassiveLineLength)
        cp ZIFI_LINE_SIZE-1
        jr nc,.match
        ld e,a
        ld d,0
        ld hl,ZiFiLine
        add hl,de
        ld (hl),c
        inc a
        ld (PassiveLineLength),a
.match:
        ld hl,(PassiveMatchPointer)
        ld a,(PassiveByte)
        cp (hl)
        jr nz,.mismatch
        inc hl
        ld (PassiveMatchPointer),hl
        ld a,(hl)
        or a
        jr z,.header_found
        jr .find_header
.mismatch:
        ld a,(PassiveByte)
        cp 10
        jr z,.line_done
        ld hl,TokRecvHeader
        cp '+'
        jr nz,.store_match
        inc hl
.store_match:
        ld (PassiveMatchPointer),hl
        jr .find_header
.line_done:
        ld a,(PassiveLineLength)
        or a
        jr z,.reset_line
        dec a
        ld e,a
        ld d,0
        ld hl,ZiFiLine
        add hl,de
        xor a
        ld (hl),a
        call Net_ObserveWaitLine
.reset_line:
        xor a
        ld (PassiveLineLength),a
        ld hl,TokRecvHeader
        ld (PassiveMatchPointer),hl
        jr .find_header
.header_idle:
        call ZiFi_CheckTimeout
        jr c,.find_header
        jp .failed

.header_found:
        ld hl,0
        ld (PassiveActual),hl
        xor a
        ld (PassiveDigits),a
.read_length:
        call ZiFi_GetChar
        jr nc,.length_idle
        cp ':'
        jr z,.length_done
        cp '0'
        jr c,.failed
        cp '9'+1
        jr nc,.failed
        sub '0'
        ld c,a
        ld hl,(PassiveActual)
        add hl,hl
        ld de,hl
        add hl,hl
        add hl,hl
        add hl,de
        ld e,c
        ld d,0
        add hl,de
        ld (PassiveActual),hl
        ld a,1
        ld (PassiveDigits),a
        jr .read_length
.length_idle:
        call ZiFi_CheckTimeout
        jr c,.read_length
        jr .failed
.length_done:
        ld a,(PassiveDigits)
        or a
        jr z,.failed
        ld hl,(PassiveActual)
        ld de,(PassiveRequest)
        or a
        sbc hl,de
        jr c,.length_valid
        jr nz,.failed
.length_valid:
        ld hl,(PassiveTarget)
        ld bc,(PassiveActual)
.payload:
        ld a,b
        or c
        jr z,.payload_done
        push bc
        call ZiFi_GetChar
        pop bc
        jr nc,.payload_idle
        ld (hl),a
        inc hl
        dec bc
        jr .payload
.payload_idle:
        call ZiFi_CheckTimeout
        jr c,.payload
        jr .failed
.payload_done:
        call Passive_SubtractRead
        ld de,200
        call ZiFi_SetTimeout
        call ZiFi_WaitOk
        jr nz,.failed
        ld bc,(PassiveActual)
        or a
        ret
.failed:
        scf
        ret

; Уменьшить локальный счётчик на уже извлечённую фактическую длину. Более новое
; уведомление +IPD, принятое после этого, снова запишет точное полное значение.
Passive_SubtractRead:
        ld a,(PassiveReadLink)
        call Passive_PendingPtr
        ld e,(hl)
        inc hl
        ld d,(hl)
        push hl
        ex de,hl
        ld de,(PassiveActual)
        or a
        sbc hl,de
        jr nc,.store
        ld hl,0
.store:
        ex de,hl
        pop hl
        ld (hl),d
        dec hl
        ld (hl),e
        ret

; Собрать команду чтения пассивного сокета в общем текстовом буфере.
BuildReceiveCommand:
        ld de,AtCommand
        ld hl,CmdReceivePrefix
        call CopyZNoTerm
        ld a,(PassiveReadLink)
        add a,'0'
        ld (de),a
        inc de
        ld a,','
        ld (de),a
        inc de
        ld hl,(PassiveRequest)
        call U16_ToDec
        jp At_EndLine

; Закрыть произвольный канал ESP командой AT+CIPCLOSE=<id>.
; Вход: A — номер соединения 0..4 либо #FF; #FF означает «канала нет».
Link_Close:
        cp #FF
        ret z
        ld (CloseLinkId),a
        ld de,AtCommand
        ld hl,CmdClosePrefix
        call CopyZNoTerm
        ld a,(CloseLinkId)
        add a,'0'
        ld (de),a
        inc de
        call At_EndLine
        ld hl,AtCommand
        ld de,80
        call ZiFi_SendWait
        ret

; Закрыть управляющий TCP-канал и немедленно освободить сервер для нового входа.
Control_Close:
        ld a,(ControlId)
        call Link_Close
        jp Control_Forget

; Забыть закрытый либо неисправный управляющий канал. Во время синхронного STOR
; id data-сокета сохраняется до возврата обработчику, чтобы тот успел CIPCLOSE.
Control_Forget:
        ld a,(TransferActive)
        ld b,a
        ld a,#FF
        ld (ControlId),a
        ld a,b
        or a
        jr nz,.keep_data
        ld a,#FF
        ld (DataId),a
        xor a
        ld (DataConnected),a
        ld hl,PassivePending
        ld b,10
.clear_pending:
        ld (hl),a
        inc hl
        djnz .clear_pending
.keep_data:
        xor a
        ld (LoggedIn),a
        ld (UserAccepted),a
        ld (RenamePending),a
        ld (CommandLength),a
        ld (DataReady),a
        ld (TransferActive),a
        inc a
        ld (DataClosed),a
        ld hl,UiClientNone
        call Ui_SetClient
        jp Ui_Draw

; Отправить один блок TCP управляющего канала или данных через AT+CIPSEND.
; Вход: A — номер соединения, HL — данные, BC — длина.
; Выход: CF=0 — ESP подтвердил SEND OK; CF=1 — ошибка/тайм-аут.
;
; Обмен состоит из двух фаз:
;   1. AT+CIPSEND=<id>,<len> и ожидание одиночного приглашения '>';
;   2. ровно <len> двоичных байтов и ожидание строки SEND OK.
; Между фазами нельзя добавлять CR/LF: они стали бы частью TCP payload.
Net_Send:
        ld (SendLink),a
        ld (SendPointer),hl
        ld (SendLength),bc
        call BuildSendCommand
        ld hl,AtCommand
        call ZiFi_PutZ
        jr c,.failed
        ld de,200
        call ZiFi_SetTimeout
        call ZiFi_WaitPrompt
        jr nz,.failed
        ld hl,(SendPointer)
        ld bc,(SendLength)
        call ZiFi_PutBlock
        jr c,.failed
        ld de,300
        call ZiFi_SetTimeout
        call ZiFi_WaitSendOk
        jr nz,.failed
        or a
        ret
.failed:
        scf
        ret

; Собрать "AT+CIPSEND=<SendLink>,<SendLength>\r\n" в AtCommand.
BuildSendCommand:
        ld de,AtCommand
        ld hl,CmdSendPrefix
        call CopyZNoTerm
        ld a,(SendLink)
        add a,'0'
        ld (de),a
        inc de
        ld a,','
        ld (de),a
        inc de
        ld hl,(SendLength)
        call U16_ToDec
        jp At_EndLine

; Отправить FTP-ответ по текущему управляющему каналу. При ошибке канал считается
; потерянным: состояние сессии очищается, чтобы следующий CONNECT получил 220.
Control_Send:
        ld a,(ControlId)
        cp #FF
        jr z,.failed
        call Net_Send
        ret nc
        ; Ошибка отправки обычно означает уже закрытый TCP-канал.
        call Control_Forget
.failed:
        scf
        ret

; Отправить блок LIST/RETR по открытому data-каналу активного режима.
Data_Send:
        ld a,(DataId)
        cp #FF
        jr z,.failed
        jp Net_Send
.failed:
        scf
        ret

; Открыть сохранённую командой PORT/EPRT конечную точку активного режима.
; ESP работает в CIPMUX=1, поэтому каждому сокету нужен id 0..4. Для data-канала
; обычно берётся 4; если control уже занял 4, используется 3. BuildOpenCommand
; создаёт исходящее TCP-подключение к компьютеру-клиенту.
; Выход: CF=0 — ESP вернул OK; CF=1 — конечная точка отсутствует или недоступна.
Data_Open:
        ld a,(DataReady)
        or a
        jr z,.failed
        ld a,4
        ld b,a
        ld a,(ControlId)
        cp b
        jr nz,.id_ok
        ld b,3
.id_ok:
        ld a,b
        ld (DataId),a
        call Passive_PendingPtr
        xor a
        ld (hl),a
        inc hl
        ld (hl),a
        xor a
        ld (DataConnected),a
        ld (DataClosed),a
        call BuildOpenCommand
        ld hl,AtCommand
        ld de,1000
        call ZiFi_SendWait
        jr nz,.failed
        ld a,1
        ld (DataConnected),a
        or a
        ret
.failed:
        scf
        ret

; Собрать команду вида:
; Формат: AT+CIPSTART=<DataId>,"TCP","<DataIp>",<DataPort>\r\n
; Адрес и порт ранее строго проверены обработчиками PORT/EPRT.
BuildOpenCommand:
        ld de,AtCommand
        ld hl,CmdOpenPrefix
        call CopyZNoTerm
        ld a,(DataId)
        add a,'0'
        ld (de),a
        inc de
        ld hl,CmdOpenMiddle
        call CopyZNoTerm
        ld hl,DataIp
        call CopyZNoTerm
        ld hl,CmdOpenPort
        call CopyZNoTerm
        ld hl,(DataPort)
        call U16_ToDec
        jp At_EndLine

; Закрыть data-канал после одной операции и погасить DataReady. По FTP клиент
; обязан прислать новый PORT/EPRT перед следующей передачей, поэтому повторное
; использование старой конечной точки намеренно запрещено.
Data_Close:
        ld a,(DataId)
        cp #FF
        ret z
        ld de,AtCommand
        ld hl,CmdClosePrefix
        call CopyZNoTerm
        ld a,(DataId)
        add a,'0'
        ld (de),a
        inc de
        call At_EndLine
        ld hl,AtCommand
        ld de,80
        call ZiFi_SendWait
        ld a,1
        ld (DataClosed),a
        ld a,(DataId)
        call Passive_PendingPtr
        xor a
        ld (hl),a
        inc hl
        ld (hl),a
        ld a,#FF
        ld (DataId),a
        xor a
        ld (DataReady),a
        ld (DataConnected),a
        ret

; Постоянные AT-команд. Все готовые команды заканчиваются CR/LF и нулём;
; префиксы дополняются параметрами в AtCommand и завершаются At_EndLine.
CmdAte0:          db "ATE0",13,10,0              ; не отражать команды обратно в UART
CmdGmr:           db "AT+GMR",13,10,0            ; запросить версию прошивки ESP AT
CmdSysmsgV17:     db "AT+SYSMSG_CUR=0",13,10,0   ; синтаксис поддерживаемой AT 1.7
CmdSysmsgV2:      db "AT+SYSMSG=0",13,10,0       ; синтаксис поддерживаемой AT 2.x
CmdCwmode:        db "AT+CWMODE_DEF=1",13,10,0   ; station mode с записью в flash
CmdAutoconn:      db "AT+CWAUTOCONN=0",13,10,0   ; не подключаться к сохранённой сети
CmdQuitAp:        db "AT+CWQAP",13,10,0           ; разорвать текущее Wi-Fi-соединение
CmdCifsr:         db "AT+CIFSR",13,10,0           ; прочитать адрес станции после DHCP
CmdMux:           db "AT+CIPMUX=1",13,10,0        ; несколько TCP-сокетов с id 0..4
CmdPassive:       db "AT+CIPRECVMODE=1",13,10,0   ; включить пассивный приём TCP
CmdDinfoOff:      db "AT+CIPDINFO=0",13,10,0      ; убрать адрес отправителя из ответа
CmdServerPrefix:  db "AT+CIPSERVER=1,",0          ; открыть listener на FTP-порту
CmdTimeoutPrefix: db "AT+CIPSTO=",0               ; тайм-аут неактивного TCP-сервера
CmdServerOff:     db "AT+CIPSERVER=0",13,10,0     ; закрыть listener
CmdSendPrefix:    db "AT+CIPSEND=",0              ; объявить длину исходящего TCP-блока
CmdOpenPrefix:    db "AT+CIPSTART=",0             ; открыть исходящий data-сокет
CmdOpenMiddle:    db ",",'"',"TCP",'"',",",'"',0
CmdOpenPort:      db '"',",",0
CmdClosePrefix:   db "AT+CIPCLOSE=",0             ; закрыть сокет по номеру
CmdReceivePrefix: db "AT+CIPRECVDATA=",0          ; забрать часть пассивного буфера
TokRecvHeader:    db "+CIPRECVDATA,",0            ; формат SDK 3.0.6: +CIPRECVDATA,<длина>:
TokIpd:           db "+IPD,",0
TokAtVersion:     db "AT version:",0
TokNotSupported:  db "Not Supported",0
TokStaIp:         db "STAIP",0
TokClosed:        db "CLOSED",0
TokConnectFail:   db "CONNECT FAIL",0
TokZeroIp:        db "0.0.0.0",0

; Состояние сетевого уровня. Буферы строк содержат ASCII и завершающий ноль.
NetError:         db 0                    ; 0=нет, 1=ZiFi, 2=Wi-Fi, 3=DHCP, 4=server, 5=AT
IpRetryCount:     db 0
ControlId:        db #FF                  ; id входящего управляющего TCP-сокета
DataId:           db #FF                  ; id исходящего активного data-сокета
DataConnected:    db 0
DataClosed:       db 0
DataReady:        db 0                    ; PORT/EPRT уже задал DataIp и DataPort
CloseLinkId:      db #FF
DataIp:           ds 16
DataPort:         dw 0
LocalIp:          ds 16
IpCandidate:      ds 16
IpScanPointer:    dw 0
EspVersionSeen:   db 0
EspVersionSupported: db 0
EspVersionText:   ds 31

; Состояние строковых событий и пассивного чтения пяти сокетов ESP.
EventLink:        db 0
EventLength:      db 0
EventBuffer:      ds EVENT_BUFFER_SIZE
RxBurstBuffer:    ds #BF                  ; максимум, безопасный для счётчика INIR
DeferredConnectMask: db 0                 ; CONNECT, прочитанные синхронным ожиданием
DeferredLinkMasks: db 1,2,4,8,16
PassivePending:   ds 10                   ; пять 16-битных полных длин +IPD
PassiveNoticeLength: dw 0
PassiveReadLink:  db 0
PassiveRequest:   dw 0
PassiveActual:    dw 0
PassiveTarget:    dw 0
PassiveMatchPointer: dw 0
PassiveLineLength: db 0
PassiveDigits:    db 0
PassiveByte:      db 0
ControlFeedPointer: dw 0
ControlFeedCount: dw 0
ControlRxBuffer:  ds 256

; Параметры текущей синхронной операции AT+CIPSEND.
SendLink:         db 0
SendPointer:      dw 0
SendLength:       dw 0
AtCommand:        ds AT_BUFFER_SIZE
