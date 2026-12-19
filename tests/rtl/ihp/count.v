module count(input wire clk, input wire en, input wire rst, output reg [3:0] q);
always @(posedge clk) if(rst) q<=0; else if(en) q<=q+1'b1;
endmodule
