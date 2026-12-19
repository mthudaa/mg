module count(input wire clk, input wire en, input wire rst, output reg [3:0] q);
wire inv_en;
inverter u_custom(.in(en), .out(inv_en));
always @(posedge clk) if(rst) q<=0; else if(inv_en) q<=q+1'b1;
endmodule
