// Advance the DAC code on a rising edge of the sampled divider output.
module ramp(input wire clk, input wire reset, input wire divided, output reg [7:0] code);
    reg previous;
    always @(posedge clk) begin
        if (reset) begin
            code <= 8'd0;
            previous <= 1'b0;
        end else begin
            previous <= divided;
            if (divided && !previous)
                code <= code + 8'd1;
        end
    end
endmodule
