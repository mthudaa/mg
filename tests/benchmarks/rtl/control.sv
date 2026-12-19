module control(input wire a, input wire enable, output wire drive);
    assign drive = a & enable;
endmodule
