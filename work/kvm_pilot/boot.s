# A27. Односекторная проверка для BIOS PC, без ОС, записи на диск и сетевого кода.
# Вход с диска 0x81, ровно один сектор. Выход только в два тестовых устройства.
.code16
.section .text
.global _start
.set input, 0x6000
.set tag, 32
.set channel, 0xe9
.set finish, 0xf4
_start:
    cli
    xorw %ax, %ax
    movw %ax, %ss
    movw $0x7c00, %sp
    movw %ax, %ds
    movw %ax, %es
    sti
    cmpb $0x80, %dl
    jne failed

    # EDD 1.x. Проверяем число секторов и размер сектора дополнительного диска.
    movb $0x81, %dl
    movw $info, %si
    movb $0x48, %ah
    int $0x13
    jc failed
    cmpl $32768, info+16
    jne failed
    cmpl $0, info+20
    jne failed
    cmpw $512, info+24
    jne failed
    movb $0x81, %dl
    movw $packet, %si
    movb $0x42, %ah
    int $0x13
    jc failed

    cld
    movw $input, %si
    movw $request, %di
    movw $8, %cx
    repe cmpsb
    jne failed
    addw $tag, %si
    movw $project, %di
    movw $(end_project-project), %cx
    repe cmpsb
    jne failed
    # Возвращаем метку этой доставки, исходные проверки и фиксированный кандидат.
    movw $channel, %dx
    movw $reply, %si
    movw $8, %cx
    rep outsb
    movw $(input+8), %si
    movw $(tag+original-project), %cx
    rep outsb
    movw $candidate, %si
    movw $(end_candidate-candidate), %cx
    rep outsb
    movb $16, %al
    jmp exit
failed:
    movb $17, %al
exit:
    outb %al, $finish
    cli
halt:
    hlt
    jmp halt

.balign 4, 0
packet:
    .byte 16, 0
    .word 1, input, 0
    .quad 0
info:
    .word 26
    .zero 24
request:
    .ascii "A27IN01\n"
reply:
    .ascii "A27OUT1\n"
project:
    .ascii "[[200,false],[400,false],[404,false],[429,true],[500,false],[503,true]]\n"
original:
    .ascii "{\"retry\":[429]}\n"
end_project:
candidate:
    .ascii "{\"retry\":[429,503]}\n"
end_candidate:
.org 510, 0
.word 0xaa55
