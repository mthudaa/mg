module mcu8_rom(input wire [7:0] address,output reg [15:0] data);
always @* begin
case(address)
8'd0: data=16'h10ff;
8'd1: data=16'h30f2;
8'd2: data=16'h20f4;
8'd3: data=16'h6004;
8'd4: data=16'ha002;
8'd5: data=16'h1000;
8'd6: data=16'h3000;
8'd7: data=16'h2000;
8'd8: data=16'h30f6;
8'd9: data=16'h1020;
8'd10: data=16'h3001;
8'd11: data=16'h2001;
8'd12: data=16'h5001;
8'd13: data=16'h3001;
8'd14: data=16'hb00b;
8'd15: data=16'h1001;
8'd16: data=16'h30f3;
8'd17: data=16'h20f4;
8'd18: data=16'h6002;
8'd19: data=16'ha011;
8'd20: data=16'h20f5;
8'd21: data=16'h7080;
8'd22: data=16'h30f1;
8'd23: data=16'h2000;
8'd24: data=16'h4001;
8'd25: data=16'h600f;
8'd26: data=16'h3000;
8'd27: data=16'h9007;
default:data=16'h0000;
endcase
end
endmodule
