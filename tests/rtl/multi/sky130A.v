module count(input wire clk, input wire en, input wire rst, output reg [3:0] q);
wire inv_en;
inverter_sky130 u_custom(.IN(en), .OUT(inv_en));
always @(posedge clk) if(rst) q<=0; else if(inv_en) q<=q+1'b1;
endmodule
