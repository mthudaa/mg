`timescale 1ns/1ps
module divider_tb;
    reg clk = 0, reset = 1, enable = 0;
    wire divided, observed;
    integer i, count = 0;
    reg expected;
    mbg_divider dut(.clk(clk), .reset(reset), .enable(enable), .divided(divided));
    monitor receiver(.clk(clk), .reset(reset), .divided(divided), .observed(observed));
    always #25 clk = !clk;
    initial begin
        for (i = 0; i < 100; i = i + 1) begin
            reset = (i == 0 || i == 45);
            enable = (i % 5 != 0);
            @(posedge clk);
            expected = !reset && count[3];
            count = reset ? 0 : (count + enable) % 16;
            @(negedge clk);
            if (divided !== count[3] || observed !== expected)
                $fatal(1, "Mismatch at cycle %0d", i);
        end
        $display("PASS divider and registered receiver, 100 cycles");
        $finish;
    end
endmodule
