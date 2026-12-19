// Self-checking regression with a measured macro model.
`timescale 1ns/1ps
module tb;
    reg clk = 0;
    reg en = 0;
    reg rst = 1;
    reg [3:0] expected = 0;
    wire [3:0] q;
    integer cycle;
    count dut(.clk(clk), .rst(rst), .en(en), .q(q));
    initial begin
        for (cycle = 0; cycle < 100; cycle = cycle + 1) begin
            rst = (cycle == 0 || cycle == 73);
            en = cycle % 3 != 0;
            #10 clk = 1;
            if (rst) expected = 0;
            else if (!en) expected = expected + 1;
            #9;
            if (q !== expected) $fatal(1, "cycle %0d expected %h got %h", cycle, expected, q);
            #1 clk = 0;
        end
        $display("PASS 100 clock cycles");
        $finish;
    end
endmodule
