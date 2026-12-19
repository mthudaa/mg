// One feedback rising edge every N VCO periods. Program N during reset.
module pll_divider(input wire vco, rst_n, input wire [4:0] divisor, output reg feedback);
    reg [4:0] count;
    always @(posedge vco or negedge rst_n)
        if (!rst_n) begin count <= 0; feedback <= 0; end
        else if (count == divisor - 1'b1) begin count <= 0; feedback <= 1; end
        else begin count <= count + 1'b1; feedback <= 0; end
endmodule

`ifdef SYNTHESIS
module phase_detector(input wire ref_clk, feedback, rst_n, output wire up, down);
    wire clear_n = rst_n & ~(up & down);
    gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 ref_ff(.CLK(ref_clk), .D(1'b1), .RN(clear_n), .Q(up));
    gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 fb_ff(.CLK(feedback), .D(1'b1), .RN(clear_n), .Q(down));
endmodule
`else
module phase_detector(input wire ref_clk, feedback, rst_n, output reg up, down);
    wire clear_n = rst_n & ~(up & down);
    always @(posedge ref_clk or negedge clear_n)
        if (!clear_n) up <= 0;
        else up <= 1;
    always @(posedge feedback or negedge clear_n)
        if (!clear_n) down <= 0;
        else down <= 1;
endmodule

`endif
module pll_control(input wire ref_clk, rst_n, vco, input wire [4:0] divisor,
                   output wire upb, down);
    wire feedback, up;
    assign upb = ~up;
    pll_divider divider(vco,rst_n,divisor,feedback);
    phase_detector pfd(ref_clk,feedback,rst_n,up,down);
endmodule
