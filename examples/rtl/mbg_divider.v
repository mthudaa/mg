// Registered divide-by-16 clock monitor for a mixed-signal controller.
module mbg_divider(input wire clk, input wire reset, input wire enable,
                   output wire divided);
    reg [3:0] count;
    always @(posedge clk) begin
        if (reset)
            count <= 4'd0;
        else if (enable)
            count <= count + 4'd1;
    end
    assign divided = count[3];
endmodule
