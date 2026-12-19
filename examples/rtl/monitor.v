// Capture the clock monitor in the parent clock domain.
module monitor(input wire clk, input wire reset, input wire divided, output reg observed);
    always @(posedge clk)
        observed <= reset ? 1'b0 : divided;
endmodule
