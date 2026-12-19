// Hold the bottom plates low throughout acquisition. Release reset before
// applying the MSB trial. Evaluate the latch on the falling edge of clk.
module sar_control(input wire clk, rst_n, start, cmp_ge,
                   output wire [7:0] code, result,
                   output wire busy, done, sample, sampleb, evaluate);
    wire [7:0] trial;
    sar8 core(clk, rst_n, start, cmp_ge, trial, result, busy, done);
    assign sample = start & ~busy;
    assign sampleb = ~sample;
    assign code = busy ? trial : 8'b0;
    assign evaluate = busy & ~clk;
endmodule
