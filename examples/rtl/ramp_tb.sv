`timescale 1ns/1ps
module ramp_tb;
    reg clk = 0, reset = 1, enable = 1;
    wire divided;
    wire [7:0] code;
    integer i, steps = 0;
    mbg_divider source(.clk(clk), .reset(reset), .enable(enable), .divided(divided));
    ramp dut(.clk(clk), .reset(reset), .divided(divided), .code(code));
    always #25 clk = !clk;
    initial begin
        @(negedge clk);
        reset = 0;
        for (i = 1; i <= 4096; i = i + 1) begin
            @(negedge clk);
            if (i % 16 == 9) steps = steps + 1;
            if (code !== steps[7:0])
                $fatal(1, "DAC code mismatch at cycle %0d", i);
        end
        $display("PASS all 256 digital DAC codes and wraparound");
        $finish;
    end
endmodule
